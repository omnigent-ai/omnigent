"""Saved-link validation without URL fetching or storage setup."""

import pytest

from omnigent.errors import OmnigentError
from omnigent.factory.files import validated_link_url


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "data:text/plain,hello",
        "file:///notes",
        "//example.com/doc",
        "https://",
        "https://user:secret@example.com/doc",
        "https://@example.com/doc",
        "https://example.com/a b",
        "https://example.com/a\nb",
        "https://example.com/\u200bdoc",
        "https://example.com\\@other.example/doc",
        "https://example.com:invalid/doc",
        "https://[invalid/doc",
        "https://example.com/" + "a" * 2048,
    ],
)
def test_saved_link_refuses_unsafe_or_oversized_destinations(url: str) -> None:
    """Critical safety: only bounded HTTP(S) destinations without browser escapes pass."""
    with pytest.raises(OmnigentError):
        validated_link_url(url)


@pytest.mark.parametrize(
    "url, expected",
    [
        (" https://EXAMPLE.com/Doc?q=one#Section ", "https://example.com/Doc?q=one#Section"),
        ("http://example.com:8080/doc", "http://example.com:8080/doc"),
    ],
)
def test_saved_link_preserves_path_query_and_fragment(url: str, expected: str) -> None:
    """Critical contract: canonicalization only trims whitespace and lowercases the host."""
    assert validated_link_url(url) == expected
