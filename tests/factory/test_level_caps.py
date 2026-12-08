"""The cap parser accepts only the server's supported access levels."""

import pytest

from omnigent.entities import Conversation
from omnigent.errors import OmnigentError
from omnigent.factory.notifications import read_level_cap
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_OWNER, LEVEL_READ
from omnigent.server.session_level_cap import continuation_level_cap
from omnigent.session_level_cap import TURN_LEVEL_CAP_LABEL


@pytest.mark.parametrize("cap", [LEVEL_READ, LEVEL_EDIT])
def test_supported_caps_are_read(cap: int) -> None:
    assert read_level_cap(str(cap)) == cap


@pytest.mark.parametrize("written", ["", "editor", "0", str(LEVEL_MANAGE), str(LEVEL_OWNER)])
def test_an_unreadable_cap_refuses(written: str) -> None:
    with pytest.raises(OmnigentError, match="can't be read"):
        read_level_cap(written)


@pytest.mark.parametrize("stored,requested", [(LEVEL_EDIT, LEVEL_READ), (LEVEL_READ, LEVEL_EDIT)])
def test_continuation_uses_the_lower_of_stored_and_requested_caps(
    stored: int, requested: int
) -> None:
    source = Conversation(
        id="a" * 32,
        root_conversation_id="a" * 32,
        created_at=0,
        updated_at=0,
        labels={TURN_LEVEL_CAP_LABEL: str(stored)},
    )
    assert continuation_level_cap(source, requested) == LEVEL_READ
