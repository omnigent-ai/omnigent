"""A session's binding to the one desktop device whose Mac Chrome may run its agent actions.

Stored in one session label as ``<device id>#<generation>``. Every bind writes a new
generation, so an action issued under one binding can't be claimed after an unbind or
rebind, even one back to the same device. Device ids can't contain ``#``.
"""

from __future__ import annotations

import secrets

# Written only by the session owner through the Chrome browser's desktop binding route.
CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY = "omnigent.chrome_browser.desktop_device"
# Server-owned and sticky: someone other than the owner reached the session's agent, so its
# Mac Chrome is off for good. Written on the session and its tree's root; a fork of any
# session in a marked tree is marked too, since it carries that input in its history.
FOREIGN_INPUT_LABEL_KEY = "omnigent.chrome_browser.foreign_input"
# Server-owned: the session was created as a top-level session while ``chrome_browser``
# was on, so every write to its tree since has been tracked. Mac Chrome needs it on the
# tree's root; a session from before the flag was on can't prove a clean history. Forks
# copy it from the source's root, and nothing else writes it.
PROVENANCE_TRACKED_LABEL_KEY = "omnigent.chrome_browser.provenance_tracked"


def new_desktop_binding(device_id: str) -> str:
    """The label value binding a session to *device_id*, with a fresh generation."""
    return f"{device_id}#{secrets.token_hex(8)}"


def bound_device_id(binding: str | None) -> str | None:
    """The device a binding label names, e.g. ``"device-1"``; ``None`` when unbound."""
    if not binding:
        return None
    return binding.partition("#")[0] or None
