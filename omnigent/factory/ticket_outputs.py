"""A ticket's outputs: the pull requests its work opened, recorded as ``output`` events.

A comment or edit may add outputs. Each is stored in canonical form, so the same
pull request linked twice reads as one link.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.git_providers import resolve_pr_url

OUTPUT_EVENT = "output"
PULL_REQUEST_OUTPUT = "pull_request"
OUTPUT_TYPES = (PULL_REQUEST_OUTPUT,)
#: Most outputs one comment or edit adds.
OUTPUTS_MAX = 10
OUTPUT_URL_MAX_CHARS = 2_048
PULL_REQUEST_PATH_ALIASES = ("pull", "pull-requests", "merge_requests")
# Another code host's pull request, up to its number.
_PULL_REQUEST_PATH = re.compile(
    rf"(.+?/(?:{'|'.join(PULL_REQUEST_PATH_ALIASES)})/[1-9][0-9]*)(?:/.*)?$"
)


def _invalid(message: str) -> OmnigentError:
    return OmnigentError(message, code=ErrorCode.INVALID_INPUT)


def pull_request_url(url: str) -> str:
    """*url* as one pull request's canonical link: a known provider's own canonical URL,
    else with its host in lower case and no query, fragment or page under the pull request.

    :raises OmnigentError: ``INVALID_INPUT`` when *url* isn't a pull request link.
    """
    text = url.strip()
    try:
        parts = urlsplit(text)
        host = parts.hostname
    except ValueError:
        parts, host = None, None
    if parts is None or host is None or parts.scheme not in ("https", "http"):
        raise _invalid("A pull request output needs an HTTP or HTTPS link")
    if len(text) > OUTPUT_URL_MAX_CHARS:
        raise _invalid(f"A pull request link has at most {OUTPUT_URL_MAX_CHARS} characters")
    if parts.username is not None or parts.password is not None or re.search(r"\s", text):
        raise _invalid("A pull request link can't hold credentials or spaces")
    known = resolve_pr_url(text)
    if known is not None:
        return known.url
    path = _PULL_REQUEST_PATH.match(parts.path)
    if path is None:
        raise _invalid(
            "Link a pull request, such as https://github.com/<owner>/<repo>/pull/<number>"
        )
    trimmed = urlunsplit(
        parts._replace(netloc=parts.netloc.lower(), path=path[1], query="", fragment="")
    )
    # A page under the pull request, such as its changes or one commit, canonicalizes
    # as the pull request itself does.
    known = resolve_pr_url(trimmed)
    return known.url if known is not None else trimmed


def output_events(outputs: Sequence[Mapping[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
    """The ``output`` events that record *outputs*, each pull request once.

    :raises OmnigentError: ``INVALID_INPUT`` for too many outputs, an unknown type or a
        link that isn't a pull request.
    """
    if len(outputs) > OUTPUTS_MAX:
        raise _invalid(f"Add at most {OUTPUTS_MAX} outputs at once")
    events: list[tuple[str, dict[str, Any]]] = []
    seen: set[str] = set()
    for output in outputs:
        url = output.get("url")
        if output.get("type") not in OUTPUT_TYPES or not isinstance(url, str):
            raise _invalid("An output is a pull_request with its url")
        canonical = pull_request_url(url)
        if canonical not in seen:
            seen.add(canonical)
            events.append((OUTPUT_EVENT, {"type": PULL_REQUEST_OUTPUT, "url": canonical}))
    return events


def linked_pull_requests(
    outputs: Iterable[tuple[int, Mapping[str, Any]]], limit: int
) -> list[tuple[str, int]]:
    """The first *limit* distinct pull request links in ``(position, payload)`` outputs read
    newest first, each with the position of the output that first linked it."""
    links: dict[str, int] = {}
    for position, payload in outputs:
        url = payload.get("url")
        if payload.get("type") == PULL_REQUEST_OUTPUT and isinstance(url, str):
            links.setdefault(url, position)
            if len(links) == limit:
                break
    return list(links.items())
