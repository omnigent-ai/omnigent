"""Tests for ``dev/lint/lint_deprecated_version.py``."""

from __future__ import annotations

import dev.lint.lint_deprecated_version as lint

_PY = """\
def old():  # @deprecated, remove in 0.19.0
    return 1

def bare():  # @deprecated use the other helper
    return 2

note = "@deprecated remove in 0.19.0"
"""

_TS = """\
/** @deprecated Use setNativeServerSwitcherHidden. */
export function setNativeSidebarOpen(open: boolean): void {}

/** @deprecated Compatibility with pre-typed desktops until v0.21. */
export function legacy(): void {}

const text = "@deprecated";
"""


def test_python_tag_needs_a_release_in_the_comment() -> None:
    assert lint.missing_version_lines(_PY, ".py") == [4]


def test_ts_block_comment_needs_a_release_and_strings_do_not_count() -> None:
    assert lint.missing_version_lines(_TS, ".ts") == [1]


def test_suppression_is_honored() -> None:
    source = (
        "x = 1  # @deprecated custom-lint: disable=deprecated-version -- documenting the tag\n"
    )
    assert lint.missing_version_lines(source, ".py") == []


def test_tree_names_a_removal_version_on_every_tag() -> None:
    assert lint.check() == []
