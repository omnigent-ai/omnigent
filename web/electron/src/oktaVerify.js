"use strict";

// Sign-ins the Chrome browser tab can't finish inside its picture, on the desktop's Mac
// Chrome. Okta's sign-in opens Okta Verify through a link with its own scheme, which headless
// Chrome can't ask about: the viewer hands that link, and only that one, to macOS. Some
// identity providers refuse any Chrome profile but a managed one, with a message on the page:
// the viewer tells the pane, which offers the sign-in window. The host's runner keeps the same
// lists in `omnigent/runner/chrome_sign_in_walls.py`; change both together.

const SIGN_IN_WALLS = Object.freeze(require("./signInWalls.json"));

// Okta Verify's own scheme, as its sign-in widget loads it (CUSTOM_URI challenge).
const OKTA_VERIFY_SCHEME = "com-okta-authenticator:";
const MAX_APP_LINK = 8192;
// A page may ask again and again; Okta Verify opens at most this often.
const OKTA_VERIFY_INTERVAL_MS = 5_000;

/** Whether `url` is an Okta Verify app link: that scheme exactly, nothing else. */
function isOktaVerifyLink(url) {
  if (typeof url !== "string" || url.length > MAX_APP_LINK) return false;
  return url.startsWith(OKTA_VERIFY_SCHEME) && url.length > OKTA_VERIFY_SCHEME.length;
}

/**
 * Opens Okta Verify links with `openExternal` (Electron's `shell.openExternal`), each checked
 * again here, at most once per interval across every caller. Resolves to "opened", "refused"
 * (not that scheme) or "too_soon".
 */
function createOktaVerifyOpener({
  openExternal,
  now = Date.now,
  intervalMs = OKTA_VERIFY_INTERVAL_MS,
}) {
  let openedAt = Number.NEGATIVE_INFINITY;
  return async (url) => {
    if (!isOktaVerifyLink(url)) return "refused";
    if (now() - openedAt < intervalMs) return "too_soon";
    openedAt = now();
    await openExternal(url);
    return "opened";
  };
}

function onSite(url, site) {
  try {
    const { protocol, hostname } = new URL(url);
    const host = hostname.toLowerCase();
    return protocol === "https:" && (host === site || host.endsWith(`.${site}`));
  } catch {
    return false;
  }
}

/** The walls a page at `url` could show; empty off their sites. */
function signInWallsFor(url) {
  return SIGN_IN_WALLS.filter((wall) => onSite(url, wall.site));
}

/** A page expression giving the first wall's reason the page shows, else null; nothing else. */
function wallCheckExpression(walls) {
  const pairs = JSON.stringify(walls.map((wall) => [wall.reason, wall.texts]));
  return (
    "(() => { const text = (document.body && document.body.innerText) || '';" +
    ` for (const [reason, texts] of ${pairs})` +
    " if (texts.some((t) => text.includes(t))) return reason; return null; })()"
  );
}

module.exports = {
  OKTA_VERIFY_INTERVAL_MS,
  OKTA_VERIFY_SCHEME,
  SIGN_IN_WALLS,
  createOktaVerifyOpener,
  isOktaVerifyLink,
  signInWallsFor,
  wallCheckExpression,
};
