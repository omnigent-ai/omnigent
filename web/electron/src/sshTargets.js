"use strict";

// SSH aliases a page suggests for a host this desktop has no record for. Main
// asks the user once per server, before SSH first runs with one of its
// suggestions, and records an alias only after a call the host checks a token
// for succeeds over it.

const { canonicalHostId } = require("./sshHosts");
const { validateDestination } = require("./ssh_connect");

// An allowed alias that fails is not tried again for this long.
const RETRY_MS = 5 * 60_000;

/** `alias` if it is a plain alias (no user, no options), else null. */
function suggestedAlias(alias) {
  try {
    const valid = typeof alias === "string" ? validateDestination(alias) : null;
    return valid && !valid.includes("@") ? valid : null;
  } catch {
    return null;
  }
}

/**
 * @param {{
 *   record: (serverUrl: string, hostId: string, alias: string) => void,
 *   isServerAllowed: (serverUrl: string) => boolean,
 *   allowServer: (serverUrl: string) => void,
 *   now?: () => number,
 * }} deps
 */
function createSshTargetChecks(deps) {
  const now = deps.now ?? Date.now;
  // Servers whose Allow couldn't be saved. Otherwise settings.json alone decides, so
  // removing a server there asks again for its next destination not yet proven.
  const allowedForRun = new Set();
  // Read on each check, so the saved list takes effect without a restart.
  const isAllowed = (serverUrl) => allowedForRun.has(serverUrl) || deps.isServerAllowed(serverUrl);
  // Servers the user said "Not now" to, so a server can't keep asking with new names.
  const declined = new Set();
  // Also kept here, so a record that fails to save isn't probed on every read.
  const proven = new Set();
  const failedUntil = new Map();
  // When the host last refused a suggestion's probe; a second refusal soon after is a failure.
  const refusedAt = new Map();
  const pending = new Map();
  // Servers with a question open; their other suggestions wait for a later read.
  const asking = new Set();

  // One Allow covers every host and alias the server suggests, so it is saved per server.
  function allow(serverUrl) {
    try {
      deps.allowServer(serverUrl);
    } catch (error) {
      allowedForRun.add(serverUrl);
      console.warn("[omnigent] couldn't save the SSH file access approval:", error);
    }
  }

  async function check(key, serverUrl, hostId, alias, { approve, proves }) {
    if (!isAllowed(serverUrl)) {
      asking.add(serverUrl);
      // null: the question couldn't be shown, so nothing is remembered.
      const answer = await Promise.resolve()
        .then(approve)
        .catch(() => null);
      asking.delete(serverUrl);
      if (answer !== true) {
        if (answer === false) declined.add(serverUrl);
        return false;
      }
      allow(serverUrl);
    }
    const proof = await proves().catch(() => false);
    const refusedRecently = now() - (refusedAt.get(key) ?? -Infinity) < RETRY_MS;
    refusedAt.delete(key);
    // A token refused once (it expired during the question, say) is the page's to renew.
    if (proof === "refused" && !refusedRecently) {
      refusedAt.set(key, now());
      return proof;
    }
    // Unreachable, not this host, or refusing renewed tokens too: the read goes through the server.
    if (proof !== true) {
      failedUntil.set(key, now() + RETRY_MS);
      return false;
    }
    proven.add(key);
    try {
      deps.record(serverUrl, hostId, alias);
    } catch (error) {
      console.warn("[omnigent] couldn't record the SSH alias:", error);
    }
    return true;
  }

  return {
    /**
     * Resolve true once the user allows `alias` and it proves to reach `hostId`
     * (and is recorded), "refused" the first time the host there refuses the
     * call's token, "busy" while another question for the server is open, else
     * false. Concurrent checks of one suggestion share one attempt.
     *
     * @param {string} serverUrl
     * @param {string} hostId
     * @param {string} alias A value `suggestedAlias` accepted.
     * @param {{approve: () => Promise<boolean | null>, proves: () => Promise<boolean | "refused">}} steps
     *   Ask the user (null if it couldn't); then make a token-checked call over `alias`.
     * @returns {Promise<boolean | "refused" | "busy">}
     */
    verify(serverUrl, hostId, alias, steps) {
      const key = JSON.stringify([serverUrl, canonicalHostId(hostId), alias]);
      if (proven.has(key)) return Promise.resolve(true);
      const inFlight = pending.get(key);
      if (inFlight) return inFlight;
      if (declined.has(serverUrl)) return Promise.resolve(false);
      if ((failedUntil.get(key) ?? 0) > now()) return Promise.resolve(false);
      failedUntil.delete(key);
      if (asking.has(serverUrl) && !isAllowed(serverUrl)) return Promise.resolve("busy");
      const attempt = check(key, serverUrl, hostId, alias, steps).finally(() =>
        pending.delete(key),
      );
      pending.set(key, attempt);
      return attempt;
    },
  };
}

module.exports = { createSshTargetChecks, suggestedAlias };
