// Reopen where the user was after "Restart to update".
//
// Installing an update quits and relaunches the app, which would otherwise land
// on the saved server's home page and lose the open session. Just before the
// install quits, the shell records the most recent window's in-app route in
// settings.json; the next launch opens that route once and forgets it.

"use strict";

const { serverPageOf } = require("./floating_composer_support");

/** settings.json key holding the one-shot route to reopen after an update. */
const UPDATE_RESTORE_KEY = "update_restore";

/**
 * The route a window shows on its own server, if it is worth reopening: an app
 * page (not sign-in or the floating panel) on the window's pinned server.
 *
 * @param {string | null | undefined} serverUrl The window's server identity.
 * @param {string} currentUrl The window's current top-level URL.
 * @returns {{ serverUrl: string, path: string } | null}
 */
function updateRestoreTarget(serverUrl, currentUrl) {
  if (!serverUrl || serverPageOf(currentUrl, serverUrl) !== "app") return null;
  const page = new URL(currentUrl);
  const mount = new URL(serverUrl).pathname.replace(/\/+$/, "");
  const route = page.pathname.slice(mount.length) || "/";
  const path = `${route}${page.search}${page.hash}`;
  if (path === "/") return null;
  return { serverUrl, path };
}

/**
 * Read and clear the recorded route. It is only used when it belongs to the
 * server this launch opens, so a changed default server never loads a stale
 * route from another one.
 *
 * @param {Record<string, unknown>} settings Mutated: the key is removed.
 * @param {string | null | undefined} savedServerUrl The server the launch opens.
 * @returns {{ serverUrl: string, path: string } | null}
 */
function takeUpdateRestore(settings, savedServerUrl) {
  const recorded = settings[UPDATE_RESTORE_KEY];
  Reflect.deleteProperty(settings, UPDATE_RESTORE_KEY);
  if (!recorded || typeof recorded !== "object") return null;
  const { serverUrl, path } = /** @type {Record<string, unknown>} */ (recorded);
  if (typeof serverUrl !== "string" || typeof path !== "string") return null;
  if (!savedServerUrl || serverUrl !== savedServerUrl || !path.startsWith("/")) return null;
  return { serverUrl, path };
}

module.exports = { UPDATE_RESTORE_KEY, updateRestoreTarget, takeUpdateRestore };
