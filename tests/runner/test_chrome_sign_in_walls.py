"""The app-link scheme and sign-in walls the Chrome browser viewers share."""

from __future__ import annotations

import json
import re
from pathlib import Path

from omnigent.runner.chrome_sign_in_walls import (
    OKTA_VERIFY_SCHEME,
    SIGN_IN_WALLS,
    is_okta_verify_link,
    sign_in_walls_for,
)

_ELECTRON_SRC = Path(__file__).parents[2] / "web" / "electron" / "src"


def test_only_okta_verifys_own_scheme_is_an_app_link() -> None:
    assert is_okta_verify_link("com-okta-authenticator:/deviceChallenge?challengeRequest=a")
    for url in (
        "com-okta-authenticator:",
        "com-okta-authenticatorx:/deviceChallenge",
        "COM-OKTA-AUTHENTICATOR:/deviceChallenge",
        "https://example.okta.com/",
        "zoommtg://zoom.us/join",
        "javascript:alert(1)",
        "com-okta-authenticator:/" + "a" * 9000,
        None,
    ):
        assert not is_okta_verify_link(url), url


def test_walls_apply_on_their_sites_only() -> None:
    assert sign_in_walls_for("https://example.okta.com/oauth2/v1/authorize")
    assert sign_in_walls_for("https://okta.com/x")
    for url in (
        "https://okta.com.evil.example/",
        "http://example.okta.com/",
        "https://example.com/",
    ):
        assert sign_in_walls_for(url) == [], url


def test_the_desktops_mac_chrome_keeps_the_same_lists() -> None:
    source = (_ELECTRON_SRC / "oktaVerify.js").read_text(encoding="utf-8")
    scheme = re.search(r'OKTA_VERIFY_SCHEME = "([^"]+)"', source)
    assert scheme is not None
    assert scheme.group(1) == f"{OKTA_VERIFY_SCHEME}:"
    walls = json.loads((_ELECTRON_SRC / "signInWalls.json").read_text(encoding="utf-8"))
    assert walls == [
        {"reason": wall["reason"], "site": wall["site"], "texts": list(wall["texts"])}  # type: ignore[call-overload]
        for wall in SIGN_IN_WALLS
    ]
