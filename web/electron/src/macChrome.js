"use strict";

// Electron main's own Google Chrome on the Mac: one headless Chrome per
// (server, user) on a shared profile, driven over `--remote-debugging-pipe` so
// no other process can attach, and so it dies with the app. It is kept warm (one
// persistent CDP connection, stopped after 15 min idle), relaunched on the next
// use after a crash, with the host's back-off, and stopped on quit.

const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { createHash, randomBytes } = require("node:crypto");
const { spawn } = require("node:child_process");
const { CdpConnection, createPipeTransport } = require("./macChromeCdp");

const CHROME_EXECUTABLE = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome";
// Same window as the host's Chrome (`chrome_browser_host.py`), so both stream the same layout.
const CHROME_WINDOW_SIZE = "1280,800";
// Headless screencast frames ignore an emulated deviceScaleFactor; sharpness comes from this flag.
const CHROME_DEVICE_SCALE_FACTOR = 2;
const RESTART_BACKOFF_MS = Object.freeze([1000, 2000, 5000, 15000, 30000, 60000]);
const STABLE_RUN_MS = 60 * 1000;
const IDLE_STOP_MS = 15 * 60 * 1000;
const LAUNCH_TIMEOUT_MS = 30 * 1000;
const STOP_GRACE_MS = 5000;
const KILL_GRACE_MS = 3000;
// A managed sign-in closes its first tab before its new profile's window opens.
const SIGN_IN_GRACE_MS = 2000;
const PROFILE_DIRECTORY_RE = /^(Default|Profile [1-9][0-9]{0,3})$/;
// Chrome's "Preload pages" off, so speculation-rules prefetch and prerender, which the
// agent's request holds never see, don't run. Best-effort: it's a preference, which a
// policy or the user can turn back on; the agent's watch stays the boundary.
const NETWORK_PREDICTION_NEVER = 2;
// Chrome's per-site Local Network Access grants, as Preferences content settings.
const LOCAL_NETWORK_GRANTS = ["local_network", "loopback_network", "local_network_access"];
const DEFAULT_PROFILE_DIRECTORY = "Default";
// Only what Chrome needs: a shell's foreign HOME keeps it from its login keychain, and
// navigation then hangs.
const CHROME_PATH_ENV = "/usr/bin:/bin:/usr/sbin:/sbin";
const LOG_TAIL_CHARS = 600;
const EXIT_REPORT_WAIT_MS = 1000;
// Chrome's first tab normally exists by its first DevTools reply; allow it a moment.
const PAGE_TARGET_WAIT_MS = 2000;
const PAGE_TARGET_POLL_MS = 50;

const MAC_CHROME_STATES = Object.freeze({
  stopped: "stopped",
  starting: "starting",
  running: "running",
  // Its pipe closed and it is on its way out; the next launch waits for it.
  exiting: "exiting",
  stopping: "stopping",
  quit: "quit",
});

class MacChromeError extends Error {
  constructor(reason, message) {
    super(message);
    this.name = "MacChromeError";
    this.reason = reason;
  }
}

/** Chrome's command line. */
function chromeLaunchArgs({
  userDataDir,
  profileDirectory = DEFAULT_PROFILE_DIRECTORY,
  headedStartUrl = null,
}) {
  if (!PROFILE_DIRECTORY_RE.test(profileDirectory)) {
    throw new MacChromeError(
      "unsafe_path",
      `Refusing Chrome profile directory ${profileDirectory}`,
    );
  }
  // A headed run is the sign-in window: the display's own scale, opened on the start page.
  const headed = typeof headedStartUrl === "string";
  return [
    ...(headed ? [] : ["--headless=new"]),
    "--remote-debugging-pipe",
    "--no-first-run",
    "--no-default-browser-check",
    "--mute-audio",
    // Each session streams its own tab; headless Chrome stops painting covered ones.
    "--disable-backgrounding-occluded-windows",
    `--window-size=${CHROME_WINDOW_SIZE}`,
    ...(headed ? [] : [`--force-device-scale-factor=${CHROME_DEVICE_SCALE_FACTOR}`]),
    // A managed profile's New Tab page may belong to a forced extension that refuses DevTools.
    headed ? headedStartUrl : "about:blank",
    // Always named: with two profiles and none named, headless Chrome opens its profile picker, not a page.
    `--profile-directory=${profileDirectory}`,
    `--user-data-dir=${userDataDir}`,
  ];
}

function chromeEnvironment({ homedir, username, shell }) {
  return {
    HOME: homedir,
    USER: username,
    LOGNAME: username,
    SHELL: shell || "/bin/zsh",
    PATH: CHROME_PATH_ENV,
  };
}

/** A readable, collision-free directory name for a server URL or user id. */
function profilePathPart(raw) {
  if (typeof raw !== "string" || raw.trim() === "") {
    throw new TypeError("A Mac Chrome profile needs a non-empty server and user");
  }
  const slug = raw
    .toLowerCase()
    .replace(/^[a-z]+:\/\//, "")
    .replace(/[^a-z0-9.-]+/g, "-")
    .replace(/^[-.]+|[-.]+$/g, "")
    .slice(0, 48);
  const digest = createHash("sha256").update(raw).digest("hex").slice(0, 10);
  return slug ? `${slug}-${digest}` : digest;
}

function macChromePaths(userDataPath, { server, user }) {
  const parts = ["chrome-browser", profilePathPart(server), profilePathPart(user)];
  const root = path.join(userDataPath, ...parts);
  return {
    parts,
    root,
    profile: path.join(root, "profile"),
    log: path.join(root, "chrome.log"),
  };
}

// Never follow a symlink: a planted link could point launch or a later reset outside userData.
function ensureSafeDirectory(base, parts) {
  fs.mkdirSync(base, { recursive: true, mode: 0o700 });
  let current = base;
  for (const part of parts) {
    current = path.join(current, part);
    let stat;
    try {
      stat = fs.lstatSync(current);
    } catch (error) {
      if (error.code !== "ENOENT") throw error;
      fs.mkdirSync(current, { mode: 0o700 });
      continue;
    }
    if (stat.isSymbolicLink() || !stat.isDirectory()) {
      throw new MacChromeError(
        "unsafe_path",
        `Refusing Mac Chrome path ${current}: it is a symlink or not a directory`,
      );
    }
    // The profile holds the user's sign-ins; keep it private even if an older run or the user widened it.
    if ((stat.mode & 0o077) !== 0) fs.chmodSync(current, 0o700);
  }
  return current;
}

function readJson(file) {
  try {
    const value = JSON.parse(fs.readFileSync(file, "utf8"));
    return value && typeof value === "object" ? value : {};
  } catch {
    return {};
  }
}

// Atomic, and never through a link: the temp file is new (O_EXCL refuses an existing name or
// a planted symlink) and unguessable, so nothing else is written and `file` stays a file.
function writeJson(file, value) {
  const temporary = `${file}.${randomBytes(8).toString("hex")}.tmp`;
  const fd = fs.openSync(temporary, "wx", 0o600);
  try {
    try {
      fs.writeFileSync(fd, JSON.stringify(value, null, 2));
    } finally {
      fs.closeSync(fd);
    }
    fs.renameSync(temporary, file);
  } catch (error) {
    fs.rmSync(temporary, { force: true });
    throw error;
  }
}

/** The entry at `file` (a link's own, not its target's), or null when there is none. */
function entryStat(file) {
  try {
    return fs.lstatSync(file);
  } catch (error) {
    if (error.code === "ENOENT") return null;
    throw error;
  }
}

function isRealDirectory(file) {
  try {
    const stat = fs.lstatSync(file);
    return stat.isDirectory() && !stat.isSymbolicLink();
  } catch {
    return false;
  }
}

/**
 * Turn off Chrome's preloading in a profile directory before Chrome starts on it; Chrome
 * keeps the rest of its Preferences as they were.
 */
function disableNetworkPrediction(profileDir, profileDirectory) {
  const directory = path.join(profileDir, profileDirectory);
  // The entry itself, never what it links to: a dangling link is a link, not an absence.
  const directoryStat = entryStat(directory);
  if (!directoryStat) fs.mkdirSync(directory, { mode: 0o700 });
  else if (directoryStat.isSymbolicLink() || !directoryStat.isDirectory()) {
    throw new MacChromeError("unsafe_path", `Refusing Chrome profile directory ${directory}`);
  }
  const file = path.join(directory, "Preferences");
  if (entryStat(file)?.isSymbolicLink()) {
    throw new MacChromeError("unsafe_path", `Refusing Chrome preferences file ${file}`);
  }
  let text = null;
  try {
    text = fs.readFileSync(file, "utf8");
  } catch (error) {
    // Only a missing file is an empty one; anything else would overwrite what it can't read.
    if (error.code !== "ENOENT") {
      throw new MacChromeError(
        "launch_failed",
        `Can't read Chrome's preferences (${error.code}), so Chrome wasn't started`,
      );
    }
  }
  let preferences = {};
  if (text !== null) {
    try {
      preferences = JSON.parse(text);
    } catch {
      preferences = null;
    }
    if (!preferences || typeof preferences !== "object" || Array.isArray(preferences)) {
      // Chrome would start over from defaults on it anyway; keep it rather than lose it.
      fs.renameSync(file, `${file}.unreadable`);
      preferences = {};
    }
  }
  const net = preferences.net && typeof preferences.net === "object" ? preferences.net : {};
  // A site's local-network "Allow" from the sign-in window would outlive it into agent runs,
  // which rely on Chrome's Local Network Access checks: each launch starts without them.
  const contentSettings = preferences.profile?.content_settings;
  const exceptions = contentSettings?.exceptions;
  const granted =
    exceptions && typeof exceptions === "object"
      ? LOCAL_NETWORK_GRANTS.filter((name) => name in exceptions)
      : [];
  if (net.network_prediction_options === NETWORK_PREDICTION_NEVER && granted.length === 0) return;
  const keptExceptions = Object.fromEntries(
    Object.entries(exceptions ?? {}).filter(([name]) => !granted.includes(name)),
  );
  writeJson(file, {
    ...preferences,
    net: { ...net, network_prediction_options: NETWORK_PREDICTION_NEVER },
    ...(granted.length > 0
      ? {
          profile: {
            ...preferences.profile,
            content_settings: { ...contentSettings, exceptions: keptExceptions },
          },
        }
      : {}),
  });
}

// chrome://flags entries that could turn off Chrome's Local Network Access checks (or their
// Private Network Access predecessors), which the agent relies on for what its own request
// holds can't see, such as a worker's earliest responses.
const LOCAL_NETWORK_FLAG_RE =
  /local-network-access|private-network-access|insecure-private-network/i;

/**
 * Keep Chrome's Local Network Access checks at their default, on: drop any chrome://flags
 * entry for them from the profile's Local State before Chrome starts (someone could set one
 * in the sign-in window). Our command line never sets them; an admin's policy is Chrome's.
 */
function keepLocalNetworkAccessOn(userDataDir) {
  const file = path.join(userDataDir, "Local State");
  let stat;
  try {
    stat = fs.lstatSync(file);
  } catch (error) {
    if (error.code === "ENOENT") return;
    throw error;
  }
  if (stat.isSymbolicLink()) {
    throw new MacChromeError("unsafe_path", `Refusing Chrome Local State ${file}`);
  }
  const state = readJson(file);
  const flags = state.browser?.enabled_labs_experiments;
  if (!Array.isArray(flags)) return;
  const kept = flags.filter((flag) => !LOCAL_NETWORK_FLAG_RE.test(String(flag)));
  if (kept.length === flags.length) return;
  writeJson(file, { ...state, browser: { ...state.browser, enabled_labs_experiments: kept } });
}

/**
 * The signed-in profile a managed Google sign-in moved into, read from
 * Chrome's `Local State`; `Default` when none other is signed in.
 */
function signedInProfileDirectory(userDataDir) {
  const profile = readJson(path.join(userDataDir, "Local State")).profile || {};
  const cache =
    profile.info_cache && typeof profile.info_cache === "object" ? profile.info_cache : {};
  const signedIn = Object.keys(cache)
    .filter(
      (name) =>
        PROFILE_DIRECTORY_RE.test(name) &&
        isRealDirectory(path.join(userDataDir, name)) &&
        Boolean(cache[name]?.user_name || cache[name]?.gaia_id),
    )
    .sort();
  const chosen = signedIn.includes(profile.last_used) ? profile.last_used : signedIn[0];
  return chosen ?? DEFAULT_PROFILE_DIRECTORY;
}

/** The end of Chrome's log, read from its end: a long-running Chrome's log can be large. */
function readLogTail(logPath) {
  let fd;
  try {
    fd = fs.openSync(logPath, "r");
    const { size } = fs.fstatSync(fd);
    // Room for the characters wanted in UTF-8, whatever their width.
    const length = Math.min(size, LOG_TAIL_CHARS * 4);
    const buffer = Buffer.alloc(length);
    fs.readSync(fd, buffer, 0, length, size - length);
    return buffer.toString("utf8").trim().slice(-LOG_TAIL_CHARS);
  } catch {
    return "";
  } finally {
    if (fd !== undefined) fs.closeSync(fd);
  }
}

/**
 * The launch transport seam: start Chrome with its DevTools on a pipe (fds
 * 3/4), stderr to `logPath` (the previous run's kept as `<logPath>.1`). Returns
 * `{ pid, transport, exited, kill }`, where `exited` resolves once with
 * `{ code, signal, error? }`.
 */
function launchPipeChrome({ executablePath, args, env, logPath, spawnProcess = spawn }) {
  const { O_WRONLY, O_CREAT, O_TRUNC, O_NOFOLLOW } = fs.constants;
  let previous = null;
  try {
    previous = fs.lstatSync(logPath);
  } catch (error) {
    if (error.code !== "ENOENT") throw error;
  }
  if (previous?.isSymbolicLink()) {
    throw new MacChromeError("unsafe_path", `Refusing Chrome log ${logPath}: it is a symlink`);
  }
  // The last run's stderr says why it crashed; the relaunch would truncate it.
  if (previous) fs.renameSync(logPath, `${logPath}.1`);
  let logFd;
  try {
    logFd = fs.openSync(logPath, O_WRONLY | O_CREAT | O_TRUNC | O_NOFOLLOW, 0o600);
  } catch (error) {
    if (error.code !== "ELOOP") throw error;
    throw new MacChromeError("unsafe_path", `Refusing Chrome log ${logPath}: it is a symlink`);
  }
  let child;
  try {
    child = spawnProcess(executablePath, args, {
      env,
      stdio: ["ignore", "ignore", logFd, "pipe", "pipe"],
    });
  } finally {
    fs.closeSync(logFd);
  }
  let spawned = false;
  child.once("spawn", () => {
    spawned = true;
  });
  const exited = new Promise((resolve) => {
    child.once("exit", (code, signal) => resolve({ code, signal }));
    // Kept for the child's life: a later failed kill (EPERM) emits `error` again, and an
    // `error` with no listener would throw in Electron main. Only a failed spawn is an exit:
    // a running Chrome stays owned until it really exits.
    child.on("error", (error) => {
      if (!spawned) resolve({ code: null, signal: null, error });
    });
  });
  const transport = createPipeTransport({ writable: child.stdio[3], readable: child.stdio[4] });
  return {
    pid: child.pid,
    transport,
    exited,
    kill(signal) {
      try {
        return child.kill(signal);
      } catch {
        return false;
      }
    },
  };
}

const delay = (ms) =>
  new Promise((resolve) => {
    setTimeout(resolve, ms);
  });

/**
 * One Mac Chrome. `ensure()` starts it lazily and resolves with its persistent
 * `CdpConnection`; concurrent calls share one launch. Nothing restarts Chrome on
 * its own: after a crash or a failed launch the next `ensure()` launches again,
 * once the back-off allows, and until then is refused with `restarting`.
 */
class MacChrome {
  constructor({
    userDataPath,
    server,
    user,
    platform = process.platform,
    executablePath = CHROME_EXECUTABLE,
    launcher = launchPipeChrome,
    userInfo = () => os.userInfo(),
    now = Date.now,
    restartBackoffMs = RESTART_BACKOFF_MS,
    stableRunMs = STABLE_RUN_MS,
    idleStopMs = IDLE_STOP_MS,
    launchTimeoutMs = LAUNCH_TIMEOUT_MS,
    stopGraceMs = STOP_GRACE_MS,
    killGraceMs = KILL_GRACE_MS,
    signInGraceMs = SIGN_IN_GRACE_MS,
    commandTimeoutMs,
    log = () => {},
  }) {
    this.userDataPath = userDataPath;
    this.paths = macChromePaths(userDataPath, { server, user });
    this.platform = platform;
    this.executablePath = executablePath;
    this.launcher = launcher;
    this.userInfo = userInfo;
    this.now = now;
    this.restartBackoffMs = restartBackoffMs.length > 0 ? restartBackoffMs : RESTART_BACKOFF_MS;
    this.stableRunMs = stableRunMs;
    this.idleStopMs = idleStopMs;
    this.launchTimeoutMs = launchTimeoutMs;
    this.stopGraceMs = stopGraceMs;
    this.killGraceMs = killGraceMs;
    this.signInGraceMs = signInGraceMs;
    this.commandTimeoutMs = commandTimeoutMs;
    this.log = log;

    this.state = MAC_CHROME_STATES.stopped;
    this.chrome = null;
    this.connection = null;
    this.startedAt = 0;
    // Failed runs in a row, and the last one's error with when the next launch may start.
    this.failures = 0;
    this.failure = null;
    this.launchGeneration = 0;
    this.attempt = null;
    this.waiter = null;
    this.idleTimer = null;
    this.lastActivityAt = 0;
    this.holds = 0;
    this.shuttingDown = null;
    this.launching = null;
    // The sign-in in progress, from `signInHeaded` until its headed Chrome ends.
    this.signIn = null;
    this.resetting = null;
    // Set while a Chrome stopped by us hasn't exited yet; settles once it has.
    this.lingering = null;
  }

  /** Whether Chrome is, or is about to be, the user's sign-in window. */
  get signingIn() {
    return this.signIn !== null;
  }

  /**
   * Resolve with the running Chrome's connection, launching it if needed. While
   * Chrome is the user's sign-in window it is refused (`signing_in`), so agents
   * and viewers never act in it; only `signInHeaded` passes `allowSignIn`.
   */
  ensure({ allowSignIn = false } = {}) {
    if (this.state === MAC_CHROME_STATES.quit) {
      return Promise.reject(new MacChromeError("quitting", "Omnigent is quitting"));
    }
    // A stopped Chrome that hasn't exited still holds the profile.
    if (this.lingering) return Promise.reject(this.lingeringError());
    if (this.platform !== "darwin") {
      return Promise.reject(
        new MacChromeError("unsupported_platform", "Mac Chrome needs the desktop app on macOS"),
      );
    }
    if (this.signingIn && !allowSignIn) {
      return Promise.reject(
        new MacChromeError(
          "signing_in",
          "Chrome is open for sign-in; try again once its window closes",
        ),
      );
    }
    // A launch during a reset would open the profile it is about to delete.
    if (this.resetting) {
      const again = () => this.ensure({ allowSignIn });
      return this.resetting.then(again, again);
    }
    this.touch();
    if (this.state === MAC_CHROME_STATES.running && this.connection && !this.connection.closed) {
      return Promise.resolve(this.connection);
    }
    if (this.shuttingDown) return this.shuttingDown.then(() => this.ensure({ allowSignIn }));
    if (this.state === MAC_CHROME_STATES.stopped) {
      const waitMs = this.backoffWaitMs();
      if (waitMs > 0) return Promise.reject(this.restartingError(waitMs));
      const ready = this.nextReady();
      this.startAttempt();
      return ready;
    }
    // A launch is under way, or a dying Chrome's exit launches again for this caller.
    return this.nextReady();
  }

  backoffWaitMs() {
    return this.failure ? Math.max(0, this.failure.retryAt - this.now()) : 0;
  }

  /** Refused during the back-off, with why the last run failed (`cause`, `causeReason`). */
  restartingError(waitMs) {
    const cause = this.failure.error;
    const error = new MacChromeError(
      "restarting",
      `Chrome isn't running (${cause.message.split("\n")[0]}); it can start again in ${Math.ceil(waitMs / 1000)} s`,
    );
    error.restartInMs = waitMs;
    error.cause = cause;
    error.causeReason = cause.reason;
    return error;
  }

  // The first relaunch after a stable run waits for nothing; each failure after that waits longer.
  recordFailure(error, { afterStableRun = false } = {}) {
    if (afterStableRun) this.failures = 0;
    const waitMs = afterStableRun
      ? 0
      : this.restartBackoffMs[Math.min(this.failures, this.restartBackoffMs.length - 1)];
    if (!afterStableRun) this.failures += 1;
    this.failure = { error, retryAt: this.now() + waitMs };
  }

  /** Record a viewer or agent action, which postpones the idle stop. */
  touch() {
    this.lastActivityAt = this.now();
  }

  /** Keep Chrome from idling out until the returned release is called (for example an open viewer). */
  hold() {
    this.holds += 1;
    let released = false;
    return () => {
      if (released) return;
      released = true;
      this.holds -= 1;
      this.touch();
    };
  }

  /** The `--profile-directory` to launch: the signed-in one `Local State` names, else `Default`. */
  profileDirectory() {
    return signedInProfileDirectory(this.paths.profile);
  }

  /**
   * Relaunch Chrome in a window on the shared profile at `startUrl` (http or https), so the
   * user can sign in, including with passkeys a headless Chrome can't show. When
   * the window's last page closes, Chrome stops; the next `ensure()` is headless.
   */
  async signInHeaded(startUrl) {
    let url;
    try {
      url = new URL(startUrl);
    } catch {
      url = null;
    }
    if (url?.protocol !== "https:" && url?.protocol !== "http:") {
      throw new MacChromeError("invalid_url", "A sign-in window opens an http(s) page");
    }
    // Set before the stop, so an ensure() queued behind it is refused rather than given the window.
    const signIn = { url: url.href };
    this.signIn = signIn;
    let connection;
    try {
      await this.stop("sign_in");
      connection = await this.ensure({ allowSignIn: true });
    } catch (error) {
      if (this.signIn === signIn) this.signIn = null;
      throw error;
    }
    // The user's activity in the window never touches the owner, so the idle stop must not close it.
    const release = this.hold();
    connection.once("close", release);
    let pending = null;
    // Chrome on macOS keeps running after its last window closes. A managed account's sign-in
    // closes its first tab and opens a new profile's window: only a page-less Chrome after the
    // grace, by a fresh look across every browser context, is a closed window.
    const checkAfterGrace = () => {
      if (pending) clearTimeout(pending);
      pending = setTimeout(() => {
        pending = null;
        if (this.connection !== connection) return;
        connection
          .send("Target.getTargets")
          .then(({ targetInfos = [] }) => {
            if (this.connection !== connection) return;
            if (!targetInfos.some((target) => target.type === "page")) {
              this.log("Mac Chrome sign-in window closed");
              this.stop("signed_in").catch(() => {});
            }
          })
          .catch(() => {});
      }, this.signInGraceMs);
    };
    // Listening before discovery starts, so a window closed meanwhile is still seen.
    connection.on("event", (method) => {
      if (method === "Target.targetDestroyed" && this.connection === connection) checkAfterGrace();
    });
    connection.once("close", () => {
      if (pending) clearTimeout(pending);
    });
    try {
      await connection.send("Target.setDiscoverTargets", { discover: true });
    } catch (error) {
      // Without discovery its close would go unseen and the sign-in would never end: stop
      // the headed Chrome, which ends the sign-in and releases its hold.
      await this.stop("sign_in_failed").catch(() => {});
      throw error;
    }
    // A window that closed before discovery started has no destruction event to come.
    checkAfterGrace();
    return connection;
  }

  // A sign-in lasts as long as the headed Chrome launched for it.
  endSignIn(handle) {
    if (handle?.signIn && handle.signIn === this.signIn) this.signIn = null;
  }

  /** Stop Chrome and delete the shared profile, signing it out of everything; the next `ensure()` starts fresh. */
  reset() {
    this.resetting ??= this.resetProfile().finally(() => {
      this.resetting = null;
    });
    return this.resetting;
  }

  async resetProfile() {
    // A stop that leaves Chrome running throws: the profile is never deleted under it.
    await this.stop("reset");
    if (this.lingering) throw this.lingeringError();
    const { profile, log, parts } = this.paths;
    // Never through a symlink: only the real directories this owner created may go.
    let current = this.userDataPath;
    for (const part of [...parts, "profile"]) {
      current = path.join(current, part);
      if (!fs.existsSync(current)) break;
      if (!isRealDirectory(current)) {
        throw new MacChromeError("unsafe_path", `Refusing to reset through ${current}`);
      }
    }
    fs.rmSync(profile, { recursive: true, force: true });
    // Launch-failure tails can name pages.
    fs.rmSync(log, { force: true });
    fs.rmSync(`${log}.1`, { force: true });
  }

  /** Stop Chrome; a later `ensure()` launches it again. */
  stop(reason = "stopped") {
    return this.shutDown(reason, MAC_CHROME_STATES.stopped);
  }

  /** Stop Chrome for good, as the app quits. */
  quit() {
    return this.shutDown("quit", MAC_CHROME_STATES.quit);
  }

  nextReady() {
    if (!this.waiter) {
      let resolve;
      let reject;
      const promise = new Promise((resolveReady, rejectReady) => {
        resolve = resolveReady;
        reject = rejectReady;
      });
      // Its callers handle a failure; one rejected before they await it isn't unhandled.
      promise.catch(() => {});
      this.waiter = { promise, resolve, reject };
    }
    return this.waiter.promise;
  }

  settleWaiter(error, connection) {
    const waiter = this.waiter;
    this.waiter = null;
    if (!waiter) return;
    if (error) waiter.reject(error);
    else waiter.resolve(connection);
  }

  startAttempt() {
    this.state = MAC_CHROME_STATES.starting;
    const generation = ++this.launchGeneration;
    const attempt = this.launch(generation).finally(() => {
      if (this.attempt === attempt) this.attempt = null;
    });
    this.attempt = attempt;
  }

  async launch(generation) {
    let handle = null;
    let connection = null;
    const signIn = this.signIn;
    try {
      if (!fs.existsSync(this.executablePath)) {
        throw new MacChromeError(
          "chrome_not_installed",
          `Google Chrome is not installed at ${this.executablePath}`,
        );
      }
      ensureSafeDirectory(this.userDataPath, [...this.paths.parts, "profile"]);
      keepLocalNetworkAccessOn(this.paths.profile);
      const profileDirectory = this.profileDirectory();
      // Every launch, headed sign-in too: a profile a sign-in created gets it before it runs headless.
      disableNetworkPrediction(this.paths.profile, DEFAULT_PROFILE_DIRECTORY);
      if (profileDirectory !== DEFAULT_PROFILE_DIRECTORY) {
        disableNetworkPrediction(this.paths.profile, profileDirectory);
      }
      handle = this.launcher({
        executablePath: this.executablePath,
        args: chromeLaunchArgs({
          userDataDir: this.paths.profile,
          profileDirectory,
          headedStartUrl: signIn?.url ?? null,
        }),
        env: chromeEnvironment(this.userInfo()),
        logPath: this.paths.log,
      });
      handle.signIn = signIn;
      connection = new CdpConnection(handle.transport, { commandTimeoutMs: this.commandTimeoutMs });
      // A stop or quit during the launch terminates this Chrome without waiting for it.
      this.launching = { handle, connection };
      await this.awaitReady(handle, connection);
      // Its pipe may close with the last reply, before anything watches it: never hand it out.
      if (connection.closed) {
        throw new MacChromeError("launch_failed", "Chrome closed its DevTools pipe as it started");
      }
      if (generation !== this.launchGeneration) {
        await this.end(handle, connection);
        return;
      }
    } catch (caught) {
      if (this.launching?.handle === handle) this.launching = null;
      if (handle) await this.end(handle, connection);
      if (generation !== this.launchGeneration) return;
      const tail = handle ? readLogTail(this.paths.log) : "";
      const error =
        caught instanceof MacChromeError
          ? caught
          : new MacChromeError("launch_failed", `Chrome did not start: ${caught.message}`);
      if (tail) error.message = `${error.message}\n${tail}`;
      this.log(`Mac Chrome launch failed: ${error.message.split("\n")[0]}`);
      // A missing Chrome or an unsafe path won't be fixed by waiting.
      if (error.reason !== "chrome_not_installed" && error.reason !== "unsafe_path") {
        this.recordFailure(error);
      }
      this.state = MAC_CHROME_STATES.stopped;
      this.settleWaiter(error);
      return;
    }
    this.launching = null;
    this.chrome = handle;
    this.connection = connection;
    this.startedAt = this.now();
    this.failure = null;
    this.state = MAC_CHROME_STATES.running;
    this.watch(handle, connection);
    this.scheduleIdleCheck(this.idleStopMs);
    this.settleWaiter(null, connection);
  }

  // The pipe's first reply is the readiness signal, with no port file to poll; then a page must exist.
  async awaitReady(handle, connection) {
    try {
      await connection.send("Browser.getVersion", {}, { timeoutMs: this.launchTimeoutMs });
      const deadline = this.now() + PAGE_TARGET_WAIT_MS;
      for (;;) {
        // oxlint-disable-next-line no-await-in-loop -- polls until Chrome's first tab appears
        const { targetInfos = [] } = await connection.send("Target.getTargets");
        if (targetInfos.some((target) => target.type === "page")) return;
        if (this.now() >= deadline) {
          throw new MacChromeError(
            "no_page",
            "Chrome opened no page; it may be showing its profile picker",
          );
        }
        // oxlint-disable-next-line no-await-in-loop -- polls until Chrome's first tab appears
        await delay(PAGE_TARGET_POLL_MS);
      }
    } catch (sendError) {
      if (sendError instanceof MacChromeError) throw sendError;
      // The pipe usually closes just before the exit is reported; prefer the exit's reason.
      const exit = await Promise.race([handle.exited, delay(EXIT_REPORT_WAIT_MS).then(() => null)]);
      if (!exit) throw sendError;
      throw new MacChromeError(
        "launch_failed",
        exit.error
          ? `Could not start Google Chrome: ${exit.error.message}`
          : `Chrome exited during startup (${exit.signal || `code ${exit.code}`})`,
      );
    }
  }

  watch(handle, connection) {
    connection.once("close", () => {
      if (this.chrome !== handle || this.connection !== connection) return;
      // Without its pipe Chrome is unusable: hand out no dead connection, and wait for its exit.
      this.connection = null;
      this.clearIdleTimer();
      this.state = MAC_CHROME_STATES.exiting;
      delay(this.killGraceMs).then(() => {
        if (this.chrome === handle) handle.kill("SIGKILL");
      });
    });
    handle.exited.then(({ code, signal }) => {
      if (this.chrome !== handle) return;
      this.chrome = null;
      this.connection = null;
      this.clearIdleTimer();
      this.endSignIn(handle);
      this.state = MAC_CHROME_STATES.stopped;
      // Chrome exits 0 only when told to quit (SIGTERM, or Browser.close from elsewhere): a stop, not a crash.
      if (code === 0 && !signal) {
        this.failures = 0;
        this.failure = null;
        this.log("Mac Chrome quit cleanly");
      } else {
        const error = new MacChromeError(
          "chrome_exited",
          `Chrome exited unexpectedly (${signal || `code ${code}`})`,
        );
        this.recordFailure(error, {
          afterStableRun: this.now() - this.startedAt >= this.stableRunMs,
        });
        const tail = readLogTail(this.paths.log);
        this.log(`Mac Chrome ${error.message}${tail ? `\n${tail}` : ""}`);
      }
      // Its listeners hear only now, with the state settled: one may quit, which stays quit.
      connection.close();
      if (this.state !== MAC_CHROME_STATES.stopped) return;
      // A caller waiting on the dying Chrome gets a new one, unless the back-off says wait.
      if (!this.waiter) return;
      const waitMs = this.backoffWaitMs();
      if (waitMs > 0) this.settleWaiter(this.restartingError(waitMs));
      else this.startAttempt();
    });
  }

  // One timer per idle period, not per action: `touch()` only stamps a time.
  scheduleIdleCheck(afterMs) {
    this.clearIdleTimer();
    this.idleTimer = setTimeout(() => {
      this.idleTimer = null;
      if (this.state !== MAC_CHROME_STATES.running) return;
      const idleFor = this.now() - this.lastActivityAt;
      if (this.holds > 0) this.scheduleIdleCheck(this.idleStopMs);
      else if (idleFor >= this.idleStopMs) {
        this.log("Mac Chrome idle; stopping");
        this.stop("idle").catch(() => {});
      } else this.scheduleIdleCheck(this.idleStopMs - idleFor);
    }, afterMs);
  }

  clearIdleTimer() {
    if (this.idleTimer) clearTimeout(this.idleTimer);
    this.idleTimer = null;
  }

  shutDown(reason, finalState) {
    if (this.state === MAC_CHROME_STATES.quit) return this.shuttingDown ?? Promise.resolve();
    if (this.shuttingDown) {
      // A quit during a stop rides on it; the stop then ends in the quit state.
      if (finalState === MAC_CHROME_STATES.quit) this.state = MAC_CHROME_STATES.quit;
      return this.shuttingDown;
    }
    const shuttingDown = this.stopChrome(reason, finalState).finally(() => {
      if (this.shuttingDown === shuttingDown) this.shuttingDown = null;
    });
    this.shuttingDown = shuttingDown;
    return shuttingDown;
  }

  async stopChrome(reason, finalState) {
    this.launchGeneration += 1;
    this.clearIdleTimer();
    const handle = this.chrome;
    const connection = this.connection;
    const launching = this.launching;
    this.chrome = null;
    this.connection = null;
    this.launching = null;
    this.endSignIn(handle);
    this.endSignIn(launching?.handle);
    this.state = finalState === MAC_CHROME_STATES.quit ? finalState : MAC_CHROME_STATES.stopping;
    this.settleWaiter(
      new MacChromeError(
        reason === "quit" ? "quitting" : "stopped",
        reason === "quit" ? "Omnigent is quitting" : "Mac Chrome was stopped",
      ),
    );
    const attempt = this.attempt;
    const handles = [handle, launching?.handle];
    const gone = await Promise.all([
      handle ? this.terminate(handle, connection) : true,
      // A Chrome still starting may never answer Browser.close; signal it at once.
      launching
        ? this.terminate(launching.handle, launching.connection, { graceful: false })
        : true,
    ]);
    if (attempt) await attempt;
    if (this.state !== MAC_CHROME_STATES.quit) this.state = MAC_CHROME_STATES.stopped;
    // Stopping on purpose starts the back-off over.
    this.failures = 0;
    this.failure = null;
    const lingering = handles.filter((child, index) => child && !gone[index]);
    if (lingering.length > 0) {
      this.holdUntilExited(lingering);
      if (finalState !== MAC_CHROME_STATES.quit) throw this.lingeringError();
    }
    this.log(`Mac Chrome stopped (${reason})`);
  }

  /**
   * Chromes that outlived SIGKILL may still be using the profile: nothing launches on it or
   * deletes it until they have really exited.
   */
  holdUntilExited(children) {
    const exited = Promise.all([this.lingering, ...children.map((child) => child.exited)]).then(
      () => {
        if (this.lingering === exited) this.lingering = null;
      },
    );
    this.lingering = exited;
  }

  /** Terminate a Chrome this owner no longer hands out, holding the profile if it won't exit. */
  async end(handle, connection) {
    if (!(await this.terminate(handle, connection))) this.holdUntilExited([handle]);
  }

  lingeringError() {
    return new MacChromeError(
      "stop_failed",
      "Chrome didn't exit when stopped; try again once it has",
    );
  }

  // Browser.close lets Chrome flush cookies and Preferences; signals are the fallback.
  async terminate(handle, connection, { graceful = true } = {}) {
    let gone = false;
    const exited = handle.exited.then(() => {
      gone = true;
    });
    const exitWithin = (ms) => Promise.race([exited, delay(ms)]);
    if (graceful && connection && !connection.closed) {
      connection.send("Browser.close", {}, { timeoutMs: this.stopGraceMs }).catch(() => {});
      await exitWithin(this.stopGraceMs);
    }
    if (!gone) {
      handle.kill("SIGTERM");
      await exitWithin(this.killGraceMs);
    }
    if (!gone) {
      handle.kill("SIGKILL");
      await exitWithin(this.killGraceMs);
    }
    connection?.close();
    if (!gone) this.log(`Mac Chrome pid ${handle.pid} did not exit`);
    return gone;
  }
}

/** One Mac Chrome per (server, user), all stopped together on quit. */
function createMacChromeOwners(options) {
  const owners = new Map();
  let quitting = false;
  return {
    get({ server, user }) {
      const { root } = macChromePaths(options.userDataPath, { server, user });
      let owner = owners.get(root);
      if (!owner) {
        // Closed once quitting starts, so no owner made meanwhile outlives the quit.
        if (quitting) throw new MacChromeError("quitting", "Omnigent is quitting");
        owner = new MacChrome({ ...options, server, user });
        owners.set(root, owner);
      }
      return owner;
    },
    async quitAll() {
      quitting = true;
      await Promise.all([...owners.values()].map((owner) => owner.quit()));
    },
  };
}

module.exports = {
  CHROME_DEVICE_SCALE_FACTOR,
  CHROME_EXECUTABLE,
  CHROME_WINDOW_SIZE,
  IDLE_STOP_MS,
  MAC_CHROME_STATES,
  MacChrome,
  MacChromeError,
  RESTART_BACKOFF_MS,
  STABLE_RUN_MS,
  chromeEnvironment,
  chromeLaunchArgs,
  createMacChromeOwners,
  launchPipeChrome,
  macChromePaths,
  profilePathPart,
  readJson,
  readLogTail,
  signedInProfileDirectory,
  writeJson,
};
