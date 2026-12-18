"use strict";

// Electron main's own Google Chrome on the Mac: one headless Chrome per
// (server, user) on a shared profile, driven over `--remote-debugging-pipe` so
// no other process can attach. It is kept warm (pre-launch, one persistent CDP
// connection, stop after 15 min idle), restarted with the host's back-off when
// it crashes, and stopped on quit.

const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { createHash } = require("node:crypto");
const { EventEmitter } = require("node:events");
const { execFile, spawn } = require("node:child_process");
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
// Chrome's "Preload pages" off: no speculation-rules prefetch or prerender, which the
// agent's request holds never see, so a page can't use them to reach the Mac's localhost.
const NETWORK_PREDICTION_NEVER = 2;
const DEFAULT_PROFILE_DIRECTORY = "Default";
// A shell's foreign HOME keeps Chrome from its login keychain and navigation then hangs.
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
  restarting: "restarting",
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

/** Chrome's command line, with `--user-data-dir` last so `parseUserDataDir` reads it exactly. */
function chromeLaunchArgs({
  profileDir,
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
    // Last, because ps parsing ends the value at the next " -" and the path may contain spaces.
    `--user-data-dir=${profileDir}`,
  ];
}

/** The `--user-data-dir` of a `ps` command line, or null. */
function parseUserDataDir(command) {
  const marker = " --user-data-dir=";
  const start = command.indexOf(marker);
  if (start === -1) return null;
  const rest = command.slice(start + marker.length);
  const end = rest.indexOf(" -");
  return end === -1 ? rest : rest.slice(0, end);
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
    meta: path.join(root, "profile.json"),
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

function writeJson(file, value) {
  const temporary = `${file}.${process.pid}.tmp`;
  fs.writeFileSync(temporary, JSON.stringify(value, null, 2), { mode: 0o600 });
  fs.renameSync(temporary, file);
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
  if (!fs.existsSync(directory)) fs.mkdirSync(directory, { mode: 0o700 });
  if (!isRealDirectory(directory)) {
    throw new MacChromeError("unsafe_path", `Refusing Chrome profile directory ${directory}`);
  }
  const file = path.join(directory, "Preferences");
  if (fs.existsSync(file) && fs.lstatSync(file).isSymbolicLink()) {
    throw new MacChromeError("unsafe_path", `Refusing Chrome preferences file ${file}`);
  }
  let preferences = {};
  if (fs.existsSync(file)) {
    try {
      preferences = JSON.parse(fs.readFileSync(file, "utf8"));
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
  if (net.network_prediction_options === NETWORK_PREDICTION_NEVER) return;
  writeJson(file, {
    ...preferences,
    net: { ...net, network_prediction_options: NETWORK_PREDICTION_NEVER },
  });
}

/**
 * The signed-in profile a managed Google sign-in moved into, read from
 * Chrome's `Local State`; `Default` when none other is signed in.
 */
function signedInProfileDirectory(profileDir) {
  const profile = readJson(path.join(profileDir, "Local State")).profile || {};
  const cache =
    profile.info_cache && typeof profile.info_cache === "object" ? profile.info_cache : {};
  const signedIn = Object.keys(cache)
    .filter(
      (name) =>
        PROFILE_DIRECTORY_RE.test(name) &&
        isRealDirectory(path.join(profileDir, name)) &&
        Boolean(cache[name]?.user_name || cache[name]?.gaia_id),
    )
    .sort();
  const chosen = signedIn.includes(profile.last_used) ? profile.last_used : signedIn[0];
  return chosen ?? DEFAULT_PROFILE_DIRECTORY;
}

function readLogTail(logPath) {
  try {
    return fs.readFileSync(logPath, "utf8").trim().slice(-LOG_TAIL_CHARS);
  } catch {
    return "";
  }
}

function defaultProcessCommand(pid) {
  return new Promise((resolve) => {
    execFile("/bin/ps", ["-ww", "-o", "command=", "-p", String(pid)], (error, stdout) => {
      resolve(error ? null : String(stdout).trim() || null);
    });
  });
}

/**
 * The launch transport seam: start Chrome with its DevTools on a pipe (fds
 * 3/4), stderr to `logPath`. Returns `{ pid, transport, exited, kill }`, where
 * `exited` resolves once with `{ code, signal, error? }`.
 */
function launchPipeChrome({ executablePath, args, env, logPath, spawnProcess = spawn }) {
  const { O_WRONLY, O_CREAT, O_TRUNC, O_NOFOLLOW } = fs.constants;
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
  const exited = new Promise((resolve) => {
    child.once("exit", (code, signal) => resolve({ code, signal }));
    // Kept for the child's life: a later failed kill (EPERM) emits `error` again, and an
    // `error` with no listener would throw in Electron main.
    child.on("error", (error) => resolve({ code: null, signal: null, error }));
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
 * `CdpConnection`; concurrent calls share one launch. Emits `started`,
 * `exited` (a crash, with `restartInMs`), `launch_failed` and `stopped`
 * (`reason`: stopped, quit, idle or exited).
 */
class MacChrome extends EventEmitter {
  constructor({
    userDataPath,
    server,
    user,
    platform = process.platform,
    executablePath = CHROME_EXECUTABLE,
    launcher = launchPipeChrome,
    userInfo = () => os.userInfo(),
    processCommand = defaultProcessCommand,
    kill = (pid, signal) => process.kill(pid, signal),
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
    super();
    this.userDataPath = userDataPath;
    this.paths = macChromePaths(userDataPath, { server, user });
    this.platform = platform;
    this.executablePath = executablePath;
    this.launcher = launcher;
    this.userInfo = userInfo;
    this.processCommand = processCommand;
    this.kill = kill;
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
    this.failures = 0;
    this.lastError = null;
    this.launchGeneration = 0;
    this.attempt = null;
    this.waiters = null;
    this.restartTimer = null;
    this.idleTimer = null;
    this.lastActivityAt = 0;
    this.holds = 0;
    this.shuttingDown = null;
    this.launching = null;
    this.headedStartUrl = null;
    this.headed = false;
    this.backoffSkipped = false;
    this.restartAt = 0;
    this.signInPending = false;
    this.resetting = null;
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
    if (this.platform !== "darwin") {
      return Promise.reject(
        new MacChromeError("unsupported_platform", "Mac Chrome needs the desktop app on macOS"),
      );
    }
    const signingIn =
      this.signInPending ||
      this.headedStartUrl !== null ||
      (this.state === MAC_CHROME_STATES.running && this.headed);
    if (signingIn && !allowSignIn) {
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
    if (this.state === MAC_CHROME_STATES.restarting && this.restartTimer) {
      if (!this.takeBackoffSkip()) return Promise.reject(this.restartingError());
      clearTimeout(this.restartTimer);
      this.restartTimer = null;
      const ready = this.nextReady();
      this.startAttempt();
      return ready;
    }
    const ready = this.nextReady();
    if (this.state === MAC_CHROME_STATES.stopped) this.startAttempt();
    // Otherwise a launch is under way, or a dying Chrome's exit relaunches at once for these waiters.
    return ready;
  }

  // A waiting caller may skip the first restart wait after a stable run, never more:
  // a caller retrying against a Chrome that keeps failing must not launch it in a loop.
  takeBackoffSkip() {
    if (this.backoffSkipped) return false;
    this.backoffSkipped = true;
    return true;
  }

  restartingError() {
    const restartInMs = Math.max(0, this.restartAt - this.now());
    const error = new MacChromeError(
      "restarting",
      `Chrome keeps failing to start; it tries again in ${Math.ceil(restartInMs / 1000)} s`,
    );
    error.restartInMs = restartInMs;
    return error;
  }

  /** Start Chrome in the background if this profile has run before; returns whether it did. */
  prelaunch() {
    if (this.platform !== "darwin" || this.state === MAC_CHROME_STATES.quit) return false;
    if (!fs.existsSync(path.join(this.paths.profile, "Local State"))) return false;
    this.ensure().catch((error) => this.log(`Mac Chrome pre-launch failed: ${error.message}`));
    return true;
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

  status() {
    return {
      state: this.state,
      pid: this.chrome?.pid ?? null,
      headed: this.chrome ? this.headed : false,
      failures: this.failures,
      lastError: this.lastError?.message ?? null,
    };
  }

  /** The `--profile-directory` the next launch uses: the recorded one, else a signed-in one. */
  profileDirectory() {
    const recorded = readJson(this.paths.meta).profileDirectory;
    if (
      typeof recorded === "string" &&
      PROFILE_DIRECTORY_RE.test(recorded) &&
      isRealDirectory(path.join(this.paths.profile, recorded))
    ) {
      return recorded;
    }
    return signedInProfileDirectory(this.paths.profile);
  }

  /** Remember the profile a managed sign-in created, so later launches skip Chrome's profile picker. */
  recordProfileDirectory(name) {
    if (typeof name !== "string" || !PROFILE_DIRECTORY_RE.test(name)) {
      throw new MacChromeError("unsafe_path", `Refusing Chrome profile directory ${String(name)}`);
    }
    if (!isRealDirectory(path.join(this.paths.profile, name))) {
      throw new MacChromeError("unsafe_path", `Chrome has no profile directory ${name}`);
    }
    ensureSafeDirectory(this.userDataPath, this.paths.parts);
    writeJson(this.paths.meta, { ...readJson(this.paths.meta), profileDirectory: name });
    return name;
  }

  /**
   * Relaunch Chrome in a window on the shared profile at `startUrl` (https), so the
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
    if (url?.protocol !== "https:") {
      throw new MacChromeError("invalid_url", "A sign-in window opens an https page");
    }
    // Set before the stop, so an ensure() queued behind it is refused rather than given the window.
    this.signInPending = true;
    let connection;
    try {
      await this.stop("sign_in");
      this.headedStartUrl = url.href;
      connection = await this.ensure({ allowSignIn: true });
    } finally {
      // Only this launch is headed: a restart after a crash, or the next use, is headless.
      this.headedStartUrl = null;
      this.signInPending = false;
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
    await connection.send("Target.setDiscoverTargets", { discover: true });
    return connection;
  }

  /** Stop Chrome and delete the shared profile, signing it out of everything; the next `ensure()` starts fresh. */
  reset() {
    this.resetting ??= this.resetProfile().finally(() => {
      this.resetting = null;
    });
    return this.resetting;
  }

  async resetProfile() {
    await this.stop("reset");
    // A Chrome an earlier run left on the profile would write its cookies back.
    await this.stopLeftover();
    const { profile, meta, log, parts } = this.paths;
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
    fs.rmSync(meta, { force: true });
    // Launch-failure tails can name pages.
    fs.rmSync(log, { force: true });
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
    if (!this.waiters) {
      let resolve;
      let reject;
      const promise = new Promise((resolveReady, rejectReady) => {
        resolve = resolveReady;
        reject = rejectReady;
      });
      // A pre-launch has no caller to see a failure; it is logged instead.
      promise.catch(() => {});
      this.waiters = { promise, resolve, reject };
    }
    return this.waiters.promise;
  }

  settleWaiters(error, connection) {
    const waiters = this.waiters;
    this.waiters = null;
    if (!waiters) return;
    if (error) waiters.reject(error);
    else waiters.resolve(connection);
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
    let version;
    try {
      if (!fs.existsSync(this.executablePath)) {
        throw new MacChromeError(
          "chrome_not_installed",
          `Google Chrome is not installed at ${this.executablePath}`,
        );
      }
      ensureSafeDirectory(this.userDataPath, [...this.paths.parts, "profile"]);
      await this.stopLeftover();
      if (generation !== this.launchGeneration) return;
      const profileDirectory = this.profileDirectory();
      // Every launch, headed sign-in too: a profile a sign-in created gets it before it runs headless.
      disableNetworkPrediction(this.paths.profile, DEFAULT_PROFILE_DIRECTORY);
      if (profileDirectory !== DEFAULT_PROFILE_DIRECTORY) {
        disableNetworkPrediction(this.paths.profile, profileDirectory);
      }
      handle = this.launcher({
        executablePath: this.executablePath,
        args: chromeLaunchArgs({
          profileDir: this.paths.profile,
          profileDirectory,
          headedStartUrl: this.headedStartUrl,
        }),
        env: chromeEnvironment(this.userInfo()),
        logPath: this.paths.log,
      });
      connection = new CdpConnection(handle.transport, { commandTimeoutMs: this.commandTimeoutMs });
      // A stop or quit during the launch terminates this Chrome without waiting for it.
      this.launching = { handle, connection };
      version = await this.awaitReady(handle, connection);
      if (generation !== this.launchGeneration) {
        await this.terminate(handle, connection);
        return;
      }
    } catch (caught) {
      if (this.launching?.handle === handle) this.launching = null;
      if (handle) await this.terminate(handle, connection);
      if (generation !== this.launchGeneration) return;
      const tail = handle ? readLogTail(this.paths.log) : "";
      const error =
        caught instanceof MacChromeError
          ? caught
          : new MacChromeError("launch_failed", `Chrome did not start: ${caught.message}`);
      if (tail) error.message = `${error.message}\n${tail}`;
      this.lastError = error;
      this.log(`Mac Chrome launch failed: ${error.message.split("\n")[0]}`);
      let restartInMs = null;
      if (error.reason === "chrome_not_installed" || error.reason === "unsafe_path") {
        this.state = MAC_CHROME_STATES.stopped;
      } else {
        restartInMs = this.scheduleRestart();
      }
      this.settleWaiters(error);
      this.notify("launch_failed", { error, restartInMs });
      return;
    }
    this.launching = null;
    this.headed = this.headedStartUrl !== null;
    this.chrome = handle;
    this.connection = connection;
    this.startedAt = this.now();
    this.lastError = null;
    this.state = MAC_CHROME_STATES.running;
    // No touch(): an unattended relaunch is not use, so a crash loop still reaches the idle stop.
    this.watch(handle, connection);
    this.scheduleIdleCheck(this.idleStopMs);
    this.settleWaiters(null, connection);
    this.notify("started", { pid: handle.pid, version });
  }

  // The pipe's first reply is the readiness signal, with no port file to poll; then a page must exist.
  async awaitReady(handle, connection) {
    try {
      const version = await connection.send(
        "Browser.getVersion",
        {},
        { timeoutMs: this.launchTimeoutMs },
      );
      const deadline = this.now() + PAGE_TARGET_WAIT_MS;
      for (;;) {
        // oxlint-disable-next-line no-await-in-loop -- polls until Chrome's first tab appears
        const { targetInfos = [] } = await connection.send("Target.getTargets");
        if (targetInfos.some((target) => target.type === "page")) return version;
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
      // Without its pipe Chrome is unusable: hand out no dead connection, and let its exit relaunch.
      this.connection = null;
      this.clearIdleTimer();
      this.state = MAC_CHROME_STATES.restarting;
      delay(this.killGraceMs).then(() => {
        if (this.chrome === handle) handle.kill("SIGKILL");
      });
    });
    handle.exited.then(({ code, signal }) => {
      if (this.chrome !== handle) return;
      this.chrome = null;
      this.connection = null;
      this.clearIdleTimer();
      connection.close();
      // Chrome exits 0 only when told to quit (SIGTERM, or Browser.close from elsewhere): a stop, not a crash.
      if (code === 0 && !signal) {
        this.lastError = null;
        this.failures = 0;
        this.backoffSkipped = false;
        this.log("Mac Chrome quit cleanly; not restarting it");
        if (this.waiters) this.startAttempt();
        else this.state = MAC_CHROME_STATES.stopped;
        this.notify("stopped", { reason: "exited" });
        return;
      }
      if (this.now() - this.startedAt >= this.stableRunMs) {
        this.failures = 0;
        this.backoffSkipped = false;
      }
      this.lastError = new MacChromeError(
        "chrome_exited",
        `Chrome exited unexpectedly (${signal || `code ${code}`})`,
      );
      this.log(`Mac Chrome ${this.lastError.message}`);
      let restartInMs = 0;
      if (this.waiters && this.takeBackoffSkip()) {
        this.failures += 1;
        this.startAttempt();
      } else {
        restartInMs = this.scheduleRestart();
        this.settleWaiters(this.restartingError());
      }
      this.notify("exited", { code, signal, restartInMs });
    });
  }

  // Listener faults must not break the lifecycle that emitted them.
  notify(event, payload) {
    try {
      this.emit(event, payload);
    } catch (error) {
      this.log(`Mac Chrome ${event} listener failed: ${error.message}`);
    }
  }

  scheduleRestart() {
    const restartInMs =
      this.restartBackoffMs[Math.min(this.failures, this.restartBackoffMs.length - 1)];
    this.failures += 1;
    this.state = MAC_CHROME_STATES.restarting;
    this.restartAt = this.now() + restartInMs;
    this.restartTimer = setTimeout(() => {
      this.restartTimer = null;
      if (this.state !== MAC_CHROME_STATES.restarting) return;
      // Unattended restarts end with the idle period, so a crash loop no one uses stops.
      if (this.holds === 0 && this.now() - this.lastActivityAt >= this.idleStopMs) {
        this.log("Mac Chrome idle; not restarting it");
        this.state = MAC_CHROME_STATES.stopped;
        this.failures = 0;
        this.backoffSkipped = false;
        this.notify("stopped", { reason: "idle" });
        return;
      }
      this.startAttempt();
    }, restartInMs);
    return restartInMs;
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
    const wasActive = this.state !== MAC_CHROME_STATES.stopped;
    this.launchGeneration += 1;
    if (this.restartTimer) clearTimeout(this.restartTimer);
    this.restartTimer = null;
    this.clearIdleTimer();
    const handle = this.chrome;
    const connection = this.connection;
    const launching = this.launching;
    this.chrome = null;
    this.connection = null;
    this.launching = null;
    this.state = finalState === MAC_CHROME_STATES.quit ? finalState : MAC_CHROME_STATES.stopping;
    this.settleWaiters(
      new MacChromeError(
        reason === "quit" ? "quitting" : "stopped",
        reason === "quit" ? "Omnigent is quitting" : "Mac Chrome was stopped",
      ),
    );
    const attempt = this.attempt;
    await Promise.all([
      handle ? this.terminate(handle, connection) : null,
      // A Chrome still starting may never answer Browser.close; signal it at once.
      launching
        ? this.terminate(launching.handle, launching.connection, { graceful: false })
        : null,
    ]);
    if (attempt) await attempt;
    if (this.state !== MAC_CHROME_STATES.quit) this.state = MAC_CHROME_STATES.stopped;
    this.failures = 0;
    this.backoffSkipped = false;
    if (wasActive) this.notify("stopped", { reason });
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
  }

  // A Chrome an earlier app run left on this profile holds its SingletonLock, and a new one would exit at once.
  async stopLeftover() {
    let lock;
    try {
      lock = fs.readlinkSync(path.join(this.paths.profile, "SingletonLock"));
    } catch {
      return;
    }
    const pid = Number(/-(\d+)$/.exec(lock)?.[1]);
    if (!Number.isInteger(pid) || pid <= 1 || pid === process.pid) return;
    const ownsProfile = (command) =>
      typeof command === "string" &&
      command.startsWith(`${this.executablePath} `) &&
      !command.includes(" --type=") &&
      parseUserDataDir(command) === this.paths.profile;
    for (const signal of ["SIGTERM", "SIGKILL"]) {
      // oxlint-disable-next-line no-await-in-loop -- SIGKILL only once SIGTERM's grace has run out
      if (!ownsProfile(await this.processCommand(pid))) return;
      this.log(`Stopping leftover Mac Chrome pid ${pid} with ${signal}`);
      try {
        this.kill(pid, signal);
      } catch (error) {
        if (error.code === "ESRCH") return;
        throw error;
      }
      const deadline = this.now() + this.killGraceMs;
      while (this.now() < deadline) {
        // oxlint-disable-next-line no-await-in-loop -- polls until the leftover exits
        await delay(100);
        // oxlint-disable-next-line no-await-in-loop -- polls until the leftover exits
        if (!ownsProfile(await this.processCommand(pid))) return;
      }
    }
    // Launching beside it would fail on its profile lock anyway.
    throw new MacChromeError("stop_failed", `Leftover Mac Chrome pid ${pid} did not exit`);
  }
}

/** One Mac Chrome per (server, user), all stopped together on quit. */
function createMacChromeOwners(options) {
  const owners = new Map();
  return {
    get({ server, user }) {
      const { root } = macChromePaths(options.userDataPath, { server, user });
      let owner = owners.get(root);
      if (!owner) {
        owner = new MacChrome({ ...options, server, user });
        owners.set(root, owner);
      }
      return owner;
    },
    all() {
      return [...owners.values()];
    },
    async quitAll() {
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
  parseUserDataDir,
  profilePathPart,
  signedInProfileDirectory,
};
