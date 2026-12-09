"""What a GitHub login looks like, the same rule as the web's ``web/src/lib/githubLogin.ts``.

Letters, digits and single inner hyphens, then an optional managed user's ``_`` and
enterprise code, as in ``mona-cat_octo``; ASCII only, at most 39 characters. A parity
test checks both against ``tests/fixtures/github_logins.json``.
"""

from __future__ import annotations

import re

# GitHub's cap on a login's length, a managed user's ``_`` and enterprise code included.
GITHUB_LOGIN_MAX_LENGTH = 39

_WHOLE_LOGIN = re.compile(r"[A-Za-z0-9](?:-?[A-Za-z0-9])*(?:_[A-Za-z0-9]+)?")


def looks_like_github_login(text: str) -> bool:
    """Whether *text* has the shape of a GitHub login."""
    return len(text) <= GITHUB_LOGIN_MAX_LENGTH and _WHOLE_LOGIN.fullmatch(text) is not None
