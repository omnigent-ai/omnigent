"""Closed-session markers: the row's own ``:closed:<id>`` suffix is state, user text is not."""

from __future__ import annotations

import pytest

from omnigent.util.session_lifecycle import (
    CLOSED_LABEL_KEY,
    CLOSED_LABEL_VALUE,
    has_closed_title_marker,
    is_session_closed,
    labels_with_closed_status,
    title_without_closed_marker,
)

_CONV = "405bfe154d5c0e795a2b87021bc897bf"


def test_legacy_marker_is_recognised_and_stripped() -> None:
    """A row closed the legacy way still reads as closed, and displays clean."""
    title = f"researcher:auth:closed:{_CONV}"

    assert has_closed_title_marker(title, conversation_id=_CONV)
    assert is_session_closed(None, title, conversation_id=_CONV)
    assert title_without_closed_marker(title, conversation_id=_CONV) == "researcher:auth"
    assert labels_with_closed_status(None, title, conversation_id=_CONV) == {
        CLOSED_LABEL_KEY: CLOSED_LABEL_VALUE
    }


def test_a_user_title_containing_the_words_is_not_closed() -> None:
    """A user title containing ``:closed:`` remains verbatim and open."""
    title = "release:closed:beta"

    assert not has_closed_title_marker(title, conversation_id=_CONV)
    assert not is_session_closed(None, title, conversation_id=_CONV)
    assert title_without_closed_marker(title, conversation_id=_CONV) == title
    assert labels_with_closed_status(None, title, conversation_id=_CONV) == {}


def test_another_rows_marker_does_not_close_this_row() -> None:
    """The suffix names the closed row itself, so a different id is not ours."""
    title = f"researcher:auth:closed:{'b' * 32}"

    assert not has_closed_title_marker(title, conversation_id=_CONV)
    assert title_without_closed_marker(title, conversation_id=_CONV) == title


def test_an_unknown_or_empty_id_never_matches_a_title() -> None:
    """Without the row's id a title is never read as state, even one ending in ``:closed:``."""
    title = "notes :closed:"

    for conversation_id in (None, ""):
        assert not has_closed_title_marker(title, conversation_id=conversation_id)
        assert not is_session_closed(None, title, conversation_id=conversation_id)
        assert title_without_closed_marker(title, conversation_id=conversation_id) == title
        assert labels_with_closed_status(None, title, conversation_id=conversation_id) == {}


def test_the_explicit_label_still_closes_without_a_title() -> None:
    """New closes persist the label; no title is consulted for them."""
    assert is_session_closed({CLOSED_LABEL_KEY: CLOSED_LABEL_VALUE}, conversation_id=None)
    assert not is_session_closed({"other": "value"}, "any:closed:title", conversation_id=None)


_ROW_HEX = "0123456789abcdef0123456789abcdef"


@pytest.mark.parametrize(
    "spelling",
    [
        pytest.param(_ROW_HEX, id="bare-hex"),
        pytest.param(f"conv_{_ROW_HEX}", id="pre-migration-conv-prefix"),
        pytest.param("01234567-89ab-cdef-0123-456789abcdef", id="dashed"),
        pytest.param(_ROW_HEX.upper(), id="uppercase"),
    ],
)
def test_a_tombstone_in_any_spelling_of_the_rows_id_is_recognised(spelling: str) -> None:
    """Closes before the id migration wrote ``:closed:conv_<hex>``; the row reads bare hex.

    :param spelling: How the close path wrote this row's id into the marker.
    """
    title = f"researcher:auth:closed:{spelling}"

    assert has_closed_title_marker(title, conversation_id=_ROW_HEX)
    assert is_session_closed({}, title, conversation_id=_ROW_HEX)
    assert title_without_closed_marker(title, conversation_id=_ROW_HEX) == "researcher:auth"


@pytest.mark.parametrize(
    "suffix",
    [
        pytest.param(f"conv_{'f' * 32}", id="another-rows-id"),
        pytest.param("beta", id="user-text"),
        pytest.param(f"{_ROW_HEX} extra", id="id-then-text"),
    ],
)
def test_text_after_closed_that_is_not_this_rows_id_stays_user_text(suffix: str) -> None:
    """
    Only this row's own id after ``:closed:`` marks it; anything else is part of the title.

    :param suffix: Text a user or another row's close left after ``:closed:``.
    """
    title = f"release:closed:{suffix}"

    assert not has_closed_title_marker(title, conversation_id=_ROW_HEX)
    assert title_without_closed_marker(title, conversation_id=_ROW_HEX) == title
