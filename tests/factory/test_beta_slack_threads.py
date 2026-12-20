"""Permalink grammar and root-thread selection are checked without server or database setup."""

from __future__ import annotations

import pytest

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.beta.slack_threads import parse_permalink


@pytest.mark.parametrize(
    "permalink, accepted",
    [
        ("https://slack.com/archives/C0FACTORY/p1700000000000100", True),
        (
            "https://slack.com/archives/C0FACTORY/p1700000000000200"
            "?thread_ts=1700000000.000100&cid=C0FACTORY&tracking=ignored",
            True,
        ),
        ("http://slack.com/archives/C0FACTORY/p1700000000000100", False),
        ("https://example.test/archives/C0FACTORY/p1700000000000100", False),
        ("https://slack.example.com/archives/C0FACTORY/p1700000000000100", False),
        ("https://user@slack.com/archives/C0FACTORY/p1700000000000100", False),
        ("https://slack.com:443/archives/C0FACTORY/p1700000000000100", False),
        ("https://slack.com/archives/C0FACTORY/p170000000000010", False),
        ("https://slack.com/archives/C0FACTORY", False),
        ("https://slack.com/archives/C0FACTORY/p1700000000000100#reply", False),
        ("https://slack.com/archives/C0FACTORY/p1700000000000100?cid=C0OTHER", False),
        ("https://slack.com/archives/C0FACTORY/p1700000000000100?thread_ts=bad", False),
        (
            "https://slack.com/archives/C0FACTORY/p1700000000000100"
            "?thread_ts=1700000000.000100&thread_ts=1700000000.000200",
            False,
        ),
        (
            "https://slack.com/archives/C0FACTORY/p1700000000000100?thread_ts=1700000000.00010000",
            False,
        ),
    ],
)
def test_permalink_grammar_and_root_selection(permalink: str, accepted: bool) -> None:
    """The moved syntax grid keeps strict URL refusals and reply-to-root normalization."""
    if accepted:
        assert parse_permalink(permalink) == ("C0FACTORY", "1700000000.000100")
    else:
        with pytest.raises(OmnigentError) as caught:
            parse_permalink(permalink)
        assert caught.value.code == ErrorCode.INVALID_INPUT
