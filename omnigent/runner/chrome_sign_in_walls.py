"""Sign-ins the Chrome browser tab can't finish inside its picture.

Some identity providers end a sign-in outside the page: they open an app on the
user's machine through a link with the app's own scheme (Okta Verify's
``com-okta-authenticator:``), which headless Chrome can't ask about, or refuse
any Chrome profile but a managed one, with a message on the page. The viewer
hands the app link to the pane and tells it about the message, so the pane can
open the app or offer the sign-in window. A device check (Okta FastPass) also
calls an agent on the machine's loopback, which the host's Chrome lets only
these sites' pages do.

The desktop's Mac Chrome keeps the same lists in ``web/electron/src/oktaVerify.js``;
change both together.
"""

from __future__ import annotations

import json
from urllib.parse import urlsplit

# The one app-link scheme handed to the pane: Okta Verify's, as its sign-in widget
# loads it (CUSTOM_URI challenge). Any other scheme stays Chrome's to refuse.
OKTA_VERIFY_SCHEME = "com-okta-authenticator"
_MAX_APP_LINK = 8192

_OKTA_SITE = "okta.com"

# Sites whose https pages, in the host's Chrome, may reach the host's loopback: Okta's
# device check calls Okta Verify there. Granted per origin; every other page is refused.
LOOPBACK_SITES: tuple[str, ...] = (_OKTA_SITE,)

# A page that refuses this Chrome profile, by the site it's on and the text it shows.
# ``reason`` is what the pane offers for it.
SIGN_IN_WALLS: tuple[dict[str, object], ...] = (
    {
        "reason": "managed_profile",
        "site": _OKTA_SITE,
        "texts": ("You must be on a Managed Chrome Profile",),
    },
)


def is_okta_verify_link(url: object) -> bool:
    """Whether *url* is an Okta Verify app link: that scheme exactly, nothing else."""
    if not isinstance(url, str) or len(url) > _MAX_APP_LINK:
        return False
    scheme, _, rest = url.partition(":")
    return scheme == OKTA_VERIFY_SCHEME and bool(rest)


def _on_site(url: str, site: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return urlsplit(url).scheme == "https" and (host == site or host.endswith(f".{site}"))


def loopback_origin_for(url: object) -> str | None:
    """The origin of *url* when it may reach the host's loopback, else None."""
    if not isinstance(url, str) or len(url) > _MAX_APP_LINK:
        return None
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if not any(_on_site(url, site) for site in LOOPBACK_SITES):
        return None
    return f"https://{host}" if port in (None, 443) else f"https://{host}:{port}"


def sign_in_walls_for(url: str) -> list[dict[str, object]]:
    """The walls a page at *url* could show; empty off their sites."""
    return [wall for wall in SIGN_IN_WALLS if _on_site(url, str(wall["site"]))]


def wall_check_expression(walls: list[dict[str, object]]) -> str:
    """A page expression giving the first wall's reason the page shows, else null.

    It returns only that reason: nothing of the page's own text leaves it.
    """
    pairs = [[wall["reason"], list(wall["texts"])] for wall in walls]  # type: ignore[call-overload]
    return (
        "(() => { const text = (document.body && document.body.innerText) || '';"
        f" for (const [reason, texts] of {json.dumps(pairs)})"
        " if (texts.some((t) => text.includes(t))) return reason; return null; })()"
    )
