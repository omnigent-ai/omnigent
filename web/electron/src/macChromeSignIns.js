"use strict";

// Sign-ins for the desktop's Mac Chrome, the Mac counterparts of the host's
// `chrome_profile_setup.py` and `chrome_sign_in_copy.py`:
//
// - A sign-in window: Chrome relaunches headed on the shared profile at a start
//   page (`MacChrome.signInHeaded`), and stops once its last window closes, so
//   the next use is headless again.
// - Copy from my Chrome: the user's everyday Chrome cookies for the chosen sites,
//   read and decrypted by `chromeCookieStore.js` (Keychain, `v10`), are added
//   with `Storage.setCookies` and read back to report what Chrome kept.
// - Reset: delete the shared profile, so the next use starts signed out.
//
// Results use the server's setup and copy route shapes, so the pane's dialogs
// read them unchanged. Cookie values never leave Electron main.

const cookieStore = require("./chromeCookieStore");

const DEFAULT_SIGN_IN_URL = "https://accounts.google.com/";
// The dialog lists the deployment's sites plus the user's own; more is a mistake, not a choice.
const MAX_COPY_DOMAINS = 50;
// A copy of every site names at most this many sites per list, with totals: there can be
// thousands, and the pane shows a few.
const MAX_REPORTED_COPY_SITES = 50;
const SET_COOKIES_BATCH = 200;

const SAME_SITE_FOR_DEVTOOLS = {
  no_restriction: "None",
  lax: "Lax",
  strict: "Strict",
};

const CANCELLED = Object.freeze({ status: "cancelled", error: "The sign-in was cancelled." });

/** An http(s) start page for the sign-in window, as the host takes, else the default. */
function signInStartUrl(raw) {
  if (typeof raw !== "string" || raw.length > 8192) return DEFAULT_SIGN_IN_URL;
  try {
    const url = new URL(raw);
    return url.protocol === "https:" || url.protocol === "http:" ? url.href : DEFAULT_SIGN_IN_URL;
  } catch {
    return DEFAULT_SIGN_IN_URL;
  }
}

const DOMAIN_LABEL_RE = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/;
const SINGLE_LABEL_DOMAINS = new Set(["localhost"]);
// The host's `_SHARED_SUFFIXES` (chrome_browser_profile.py): unrelated sites live under these.
const SHARED_SUFFIXES = new Set([
  "co.uk", "org.uk", "ac.uk", "gov.uk", "me.uk", "ltd.uk", "plc.uk", "net.uk",
  "com.au", "net.au", "org.au", "edu.au", "gov.au",
  "co.nz", "org.nz", "co.jp", "ne.jp", "or.jp", "ac.jp", "co.kr", "or.kr",
  "co.in", "net.in", "org.in", "co.za", "org.za", "co.il", "org.il",
  "com.br", "net.br", "org.br", "com.cn", "net.cn", "org.cn", "com.mx",
  "com.sg", "com.hk", "com.tw", "com.tr", "com.ar", "com.co", "com.my",
  "github.io", "gitlab.io", "herokuapp.com", "appspot.com", "blogspot.com",
  "azurewebsites.net", "cloudfront.net", "firebaseapp.com", "web.app",
  "netlify.app", "vercel.app", "pages.dev", "workers.dev", "s3.amazonaws.com",
]); // prettier-ignore

/**
 * `value` as a lowercase bare domain, by the host's `normalize_sign_in_domain`: no scheme,
 * port, path or wildcard; two labels at least (`localhost` aside); not a shared suffix such
 * as `co.uk`; a complete IPv4 address; encoded as Chrome stores names (UTS #46).
 */
function normalizeSignInDomain(value) {
  const raw = String(value ?? "")
    .trim()
    .toLowerCase();
  if (!raw) throw new Error("A site is empty.");
  if (/:\/\/|[/*:@?#\s]/.test(raw)) throw new Error(`${raw} isn't a bare domain like example.com.`);
  // Checked before parsing, which would complete a short address such as 10.0.0.
  const rawLabels = raw.split(".");
  if (rawLabels.every((label) => /^\d+$/.test(label))) {
    if (rawLabels.length !== 4 || rawLabels.some((label) => Number(label) > 255)) {
      throw new Error(`${raw} isn't a complete IPv4 address.`);
    }
    return rawLabels.map(Number).join(".");
  }
  let domain;
  try {
    // The URL parser applies UTS #46, as Chrome does for cookie hosts.
    domain = new URL(`http://${raw}/`).hostname;
  } catch {
    throw new Error(`${raw} isn't a valid domain.`);
  }
  const labels = domain.split(".");
  if (domain.length > 253 || !labels.every((label) => DOMAIN_LABEL_RE.test(label))) {
    throw new Error(`${raw} isn't a valid domain.`);
  }
  if (labels.length < 2 && !SINGLE_LABEL_DOMAINS.has(domain)) {
    throw new Error(`${raw} is a top-level domain; give a site's domain.`);
  }
  if (SHARED_SUFFIXES.has(domain)) {
    throw new Error(`${raw} is shared by many sites; give a site's own domain.`);
  }
  return domain;
}

/** The sites to copy, normalized and unique, or why they can't be copied. */
function copyDomains(raw) {
  if (!Array.isArray(raw) || raw.length === 0) return { error: "Choose at least one site." };
  const domains = [];
  for (const entry of raw) {
    try {
      const domain = normalizeSignInDomain(entry);
      if (!domains.includes(domain)) domains.push(domain);
    } catch (error) {
      return { error: error.message };
    }
  }
  if (domains.length > MAX_COPY_DOMAINS)
    return { error: `Copy at most ${MAX_COPY_DOMAINS} sites.` };
  return { domains };
}

/**
 * Whether a cookie with `hostKey` applies within the site `domain`, as the host's
 * `cookie_in_site`: the site, its subdomains, and domain cookies of its parents.
 */
function cookieInSite(hostKey, domain) {
  if (/^[\d.]+$/.test(domain)) return hostKey === domain;
  return (
    cookieStore.cookieAppliesToScope(hostKey, domain) ||
    cookieStore.cookieAncestorDomains(domain).includes(hostKey)
  );
}

/** A Chrome row and its plaintext as a DevTools `Network.CookieParam`, as the host's `devtools_cookie`. */
function devtoolsCookie(row, value) {
  const cookiePath = row.path && row.path.startsWith("/") ? row.path : "/";
  const cookie = {
    name: row.name,
    value,
    path: cookiePath,
    secure: Boolean(row.secure),
    httpOnly: Boolean(row.httpOnly),
  };
  if (row.hostKey.startsWith(".")) {
    cookie.domain = row.hostKey;
  } else {
    // A host-only cookie set by url stays host-only.
    const host = row.hostKey.includes(":") ? `[${row.hostKey}]` : row.hostKey;
    cookie.url = `${row.secure ? "https" : "http"}://${host}${cookiePath}`;
  }
  const electronCookie = cookieStore.toElectronCookie(row, value);
  const sameSite = SAME_SITE_FOR_DEVTOOLS[electronCookie.sameSite];
  if (sameSite) cookie.sameSite = sameSite;
  if (electronCookie.expirationDate !== undefined) cookie.expires = electronCookie.expirationDate;
  return cookie;
}

/** The `domain` Chrome reports for a cookie set from `cookie`. */
function reportedDomain(cookie) {
  if (cookie.domain) return cookie.domain;
  return cookie.url
    .split("://", 2)[1]
    .split("/", 1)[0]
    .replace(/^\[|\]$/g, "");
}

function emptyCopyResult(status, fields = {}) {
  return {
    status,
    copied: 0,
    domains: [],
    domains_copied: [],
    domains_without_cookies: [],
    domains_rejected: [],
    skipped: 0,
    ...fields,
  };
}

/** The everyday Chrome profile a copy reads: Chrome's last used one, as the host picks. */
async function everydayChromeProfile({ rootDir, fsImpl } = {}) {
  const profiles = await cookieStore.listChromeProfiles({ rootDir, fsImpl });
  return profiles[0] ?? null;
}

/**
 * Add `cookies` to Chrome; for each, whether Chrome holds it afterwards. A batch
 * Chrome refuses as a whole is retried one cookie at a time.
 */
async function addCookies(connection, cookies) {
  for (let start = 0; start < cookies.length; start += SET_COOKIES_BATCH) {
    const batch = cookies.slice(start, start + SET_COOKIES_BATCH);
    try {
      // oxlint-disable-next-line no-await-in-loop -- batches go in order on one pipe
      await connection.send("Storage.setCookies", { cookies: batch });
    } catch {
      for (const cookie of batch) {
        // oxlint-disable-next-line no-await-in-loop -- one refused cookie must not stop the rest
        await connection.send("Storage.setCookies", { cookies: [cookie] }).catch(() => {});
      }
    }
  }
  const { cookies: held = [] } = await connection.send("Storage.getCookies");
  const present = new Set(
    held.map((cookie) => JSON.stringify([cookie.domain, cookie.name, cookie.path, cookie.value])),
  );
  return cookies.map((cookie) =>
    present.has(JSON.stringify([reportedDomain(cookie), cookie.name, cookie.path, cookie.value])),
  );
}

/**
 * Copy the everyday Chrome's cookies for `domains`, or with `all` for every site it has, into
 * the Mac Chrome on `connect()`.
 *
 * @returns {Promise<object>} the copy route's result shape
 */
async function copySignInsToMacChrome({
  domains: rawDomains,
  all = false,
  connect,
  rootDir,
  run,
  fsImpl,
  readPassword = cookieStore.readSafeStoragePassword,
  // Main's own question to the user, with main's own counts; the renderer's ask isn't proof.
  confirm = async () => false,
  nowMs = Date.now(),
  log = () => {},
}) {
  const parsed = all ? { domains: [] } : copyDomains(rawDomains);
  if (parsed.error) return emptyCopyResult("invalid", { error: parsed.error });
  let { domains } = parsed;
  const profile = await everydayChromeProfile({ rootDir, fsImpl });
  if (!profile) {
    return emptyCopyResult("refused", { reason: "no_source", domains });
  }
  let rows;
  try {
    rows = all
      ? await cookieStore.readAllSitesRows({ cookieDbPath: profile.cookieDbPath, run, fsImpl })
      : await cookieStore.readCookieRows({
          cookieDbPath: profile.cookieDbPath,
          scopes: domains,
          run,
          fsImpl,
        });
  } catch (error) {
    return emptyCopyResult("failed", { error: error.message, domains });
  }
  const live = cookieStore.selectUnexpiredCookies(rows, nowMs);
  const ownSite = (row) => row.hostKey.replace(/^\./, "");
  // Every site: each cookie counts for its own site, so nothing is matched (linear).
  if (all) domains = [...new Set(live.map(ownSite))].sort();
  // Each row counts for every listed site it applies to, parents' domain cookies included.
  const selected = new Map();
  for (const row of live) {
    const sitesOfRow = all
      ? [ownSite(row)]
      : domains.filter((domain) => cookieInSite(row.hostKey, domain));
    if (sitesOfRow.length > 0) selected.set(row, sitesOfRow);
  }
  // Main's own count per site: what the user approves is what has cookies, not the renderer's list.
  const counts = new Map();
  for (const sitesOfRow of selected.values()) {
    for (const site of sitesOfRow) counts.set(site, (counts.get(site) ?? 0) + 1);
  }
  const without = domains.filter((domain) => !counts.has(domain));
  const base = {
    domains: all ? domains.slice(0, MAX_REPORTED_COPY_SITES) : domains,
    domains_without_cookies: without,
    source_profile: profile.name,
    ...(all && { sites_total: domains.length, sites_copied_total: 0 }),
  };
  const sitesWithCookies = [...counts]
    .map(([domain, count]) => ({ domain, count }))
    .sort((a, b) => b.count - a.count || a.domain.localeCompare(b.domain));
  // Asked for every request, cookies or not, and a no says nothing of either: the renderer learns
  // which sites have cookies only from a copy the user approved.
  const approved = await confirm({
    sites: sitesWithCookies,
    // Every site was asked for, not a count of them.
    requested: all ? null : domains.length,
    profileName: profile.name,
    cookieCount: selected.size,
  });
  if (!approved) {
    return emptyCopyResult("refused", {
      reason: "declined",
      error: "The copy wasn't confirmed, so nothing was copied.",
    });
  }
  // Nothing to add, so the Keychain isn't asked either.
  if (selected.size === 0) return emptyCopyResult("ok", base);
  const signingIn = () =>
    emptyCopyResult("busy", {
      ...base,
      error: "Finish signing in in the Chrome window first, then copy again.",
    });
  // Chrome is reached before the Keychain is asked, so a refused copy prompts for nothing.
  try {
    await connect();
  } catch (error) {
    if (error?.reason === "signing_in") return signingIn();
    return emptyCopyResult("failed", {
      ...base,
      error: `Your Mac's Chrome didn't start: ${error?.message ?? error}`,
    });
  }
  let key;
  try {
    key = cookieStore.deriveMacKey(await readPassword());
  } catch (error) {
    return emptyCopyResult("refused", { ...base, reason: "keychain_denied", error: error.message });
  }
  const cookies = [];
  const sites = [];
  let skipped = 0;
  for (const [row, sitesOfRow] of selected) {
    try {
      cookies.push(devtoolsCookie(row, cookieStore.decodeCookieValue(row, key)));
      sites.push(sitesOfRow);
    } catch {
      skipped += 1;
    }
  }
  if (cookies.length === 0) return emptyCopyResult("ok", { ...base, skipped });
  let kept;
  try {
    kept = await addCookies(await connect(), cookies);
  } catch (error) {
    // A sign-in window may have opened during the Keychain prompt.
    if (error?.reason === "signing_in") return { ...signingIn(), skipped };
    return emptyCopyResult("failed", {
      ...base,
      skipped,
      error:
        "Your Mac's Chrome stopped answering while the cookies were added, so some may not have been copied. Try again.",
    });
  }
  const copiedSites = new Set(sites.filter((_, index) => kept[index]).flat());
  const rejected = [...new Set(sites.filter((_, index) => !kept[index]).flat())].sort();
  const copied = kept.filter(Boolean).length;
  log(`Mac Chrome: copied ${copied} of ${cookies.length} cookies for ${domains.length} sites`);
  const domainsCopied = domains.filter((domain) => copiedSites.has(domain));
  return emptyCopyResult("ok", {
    ...base,
    skipped,
    copied,
    domains_copied: all ? domainsCopied.slice(0, MAX_REPORTED_COPY_SITES) : domainsCopied,
    domains_rejected: all ? rejected.slice(0, MAX_REPORTED_COPY_SITES) : rejected,
    ...(all && { sites_copied_total: domainsCopied.length }),
  });
}

/** What a copy would read from: the everyday Chrome profile, or why there's none. */
async function previewCopySignInsToMacChrome({ domains = [], rootDir, fsImpl } = {}) {
  const listed = copyDomains(domains).domains ?? [];
  const profile = await everydayChromeProfile({ rootDir, fsImpl });
  if (!profile) return emptyCopyResult("refused", { reason: "no_source", domains: listed });
  return emptyCopyResult("ok", { domains: listed, source_profile: profile.name });
}

/**
 * The sign-in window of one Mac Chrome owner (`macChrome.js`'s `MacChrome`).
 * Emits nothing; callers read `status()`, which uses the setup route's shape.
 */
class MacChromeSignInWindow {
  constructor({ owner, log = () => {}, now = () => new Date() }) {
    this.owner = owner;
    this.log = log;
    this.now = now;
    this.running = null;
    this.completedAt = null;
    this.lastError = null;
  }

  status() {
    const status = this.running ? "running" : this.lastError ? "failed" : "idle";
    const result = {
      status,
      sign_in_available: true,
      copy_sign_ins_available: true,
    };
    if (this.completedAt) result.setup_completed_at = this.completedAt;
    if (this.lastError && !this.running) result.error = this.lastError;
    if (this.running) result.close_when_done = true;
    return result;
  }

  /** Relaunch Chrome headed at `startUrl`; `beforeStop` runs first, e.g. to tell viewers. */
  async start(startUrl, { beforeStop = () => {} } = {}) {
    if (this.running) return { ...this.status(), status: "already_running" };
    if (typeof this.owner.signInHeaded !== "function") {
      return { status: "not_supported", error: "This desktop app can't open a sign-in window." };
    }
    const url = signInStartUrl(startUrl);
    this.lastError = null;
    const run = { connection: null, finished: false };
    this.running = run;
    try {
      beforeStop();
      run.connection = await this.owner.signInHeaded(url);
    } catch (error) {
      if (this.running !== run) return CANCELLED;
      this.running = null;
      this.lastError = `The sign-in window didn't open: ${error.message}`;
      return { status: "error", error: this.lastError };
    }
    // Cancelled while the window was opening: it opened anyway, so it closes again.
    if (this.running !== run) {
      await this.owner.stop("sign_in_cancelled").catch(() => {});
      return CANCELLED;
    }
    this.watch(run);
    return { ...this.status(), status: "started" };
  }

  // The owner stops the headed Chrome once its last window closes, which ends the connection.
  watch(run) {
    run.onClose = () => this.finish(run);
    run.connection.on("close", run.onClose);
    if (run.connection.closed) this.finish(run);
  }

  finish(run) {
    if (run.finished || this.running !== run) return;
    run.finished = true;
    this.running = null;
    run.connection.off("close", run.onClose);
    // A closed window or a quit Chrome both end setup; the profile keeps whatever was signed in.
    this.completedAt = this.now().toISOString();
    this.log("Mac Chrome sign-in window closed; the next use is headless");
  }

  /** A reset profile has no sign-in: pages that need one only until the first count again. */
  forgetCompletion() {
    this.completedAt = null;
    this.lastError = null;
  }

  /** Close the window and go back to headless, as setup/cancel does on a host. */
  async cancel() {
    const run = this.running;
    if (!run) return { status: "ok" };
    run.finished = true;
    this.running = null;
    run.connection?.off("close", run.onClose);
    await this.owner.stop("sign_in_cancelled").catch(() => {});
    return { status: "ok" };
  }
}

/** Stop Chrome and delete the shared profile, so the next use starts signed out. */
async function resetMacChromeProfile(owner) {
  try {
    await owner.reset();
    return { status: "ok" };
  } catch (error) {
    return { status: "failed", error: `The browser couldn't be reset: ${error.message}` };
  }
}

module.exports = {
  DEFAULT_SIGN_IN_URL,
  MAX_COPY_DOMAINS,
  MacChromeSignInWindow,
  cookieInSite,
  copyDomains,
  copySignInsToMacChrome,
  devtoolsCookie,
  normalizeSignInDomain,
  previewCopySignInsToMacChrome,
  resetMacChromeProfile,
  signInStartUrl,
};
