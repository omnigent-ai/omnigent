"""Tests for ``dev/lint/lint_named_session_maker.py``."""

from __future__ import annotations

import dev.lint.lint_named_session_maker as lint

_SOURCE = """\
from sqlalchemy.orm import sessionmaker
from sqlalchemy.ext.asyncio import async_sessionmaker

def open_rows(engine):
    factory = sessionmaker(bind=engine)
    other = async_sessionmaker(bind=engine)
    note = "sessionmaker()"
    return factory, other, note
"""


def test_flags_direct_sessionmaker_calls_not_the_word_in_a_string() -> None:
    assert lint.sessionmaker_lines(_SOURCE) == [5, 6]


def test_tree_keeps_raw_calls_inside_the_helper() -> None:
    assert lint.check() == []
