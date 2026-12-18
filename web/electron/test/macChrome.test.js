// Tests for src/macChrome.js, run with `node --test`. Chrome is
// test/fixtures/fakeChrome.js, a real child process that speaks CDP over
// `--remote-debugging-pipe` (fds 3/4), started through the module's own pipe
// launcher; only the platform and timings are injected, so these run on Linux CI too.

const { describe, it, afterEach } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const { CdpError } = require("../src/macChromeCdp");
const {
  MAC_CHROME_STATES,
  MacChrome,
  chromeLaunchArgs,
  createMacChromeOwners,
  launchPipeChrome,
  macChromePaths,
  profilePathPart,
  signedInProfileDirectory,
} = require("../src/macChrome");

const FAKE_CHROME = path.join(__dirname, "fixtures", "fakeChrome.js");
const SERVER = "https://omnigent.example.com";
const USER = "user@example.com";
const owners = [];

afterEach(async () => {
  await Promise.all(owners.splice(0).map((owner) => owner.quit()));
});

/** A temp userData and a `chrome` executable that execs the fake with `config`. */
function fakeChrome(config = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "mac-chrome-test-"));
  const record = path.join(dir, "record.json");
  const configPath = path.join(dir, "config.json");
  fs.writeFileSync(configPath, JSON.stringify({ record, ...config }));
  const executablePath = path.join(dir, "chrome");
  // exec keeps fds 3/4 for the fake, as Chrome would have them.
  fs.writeFileSync(
    executablePath,
    `#!/bin/sh\nFAKE_CHROME_CONFIG='${configPath}' exec '${process.execPath}' '${FAKE_CHROME}' "$@"\n`,
    { mode: 0o755 },
  );
  const userDataPath = path.join(dir, "userData");
  fs.mkdirSync(userDataPath);
  return {
    executablePath,
    userDataPath,
    launches: () => {
      try {
        return JSON.parse(fs.readFileSync(record, "utf8"));
      } catch {
        return [];
      }
    },
  };
}

function makeOwner(fake, options = {}) {
  const owner = new MacChrome({
    userDataPath: fake.userDataPath,
    server: SERVER,
    user: USER,
    platform: "darwin",
    executablePath: fake.executablePath,
    restartBackoffMs: [30, 60, 90],
    stopGraceMs: 2000,
    killGraceMs: 2000,
    launchTimeoutMs: 5000,
    ...options,
  });
  owners.push(owner);
  return owner;
}

const once = (emitter, event) =>
  new Promise((resolve) => {
    emitter.once(event, resolve);
  });
const sleep = (ms) =>
  new Promise((resolve) => {
    setTimeout(resolve, ms);
  });

function isAlive(pid) {
  try {
    process.kill(pid, 0);
    return true;
  } catch {
    return false;
  }
}

async function untilGone(pid, ms = 3000) {
  const deadline = Date.now() + ms;
  // oxlint-disable-next-line no-await-in-loop -- polls until the process exits
  while (isAlive(pid) && Date.now() < deadline) await sleep(20);
  return !isAlive(pid);
}

describe("macChrome — launch", () => {
  it("starts Chrome headless on a pipe at 2x, on the shared profile, with a minimal environment", async () => {
    const fake = fakeChrome();
    const owner = makeOwner(fake);
    const connection = await owner.ensure();
    assert.equal(owner.status().state, MAC_CHROME_STATES.running);
    const [launch] = fake.launches();
    const profileDir = path.join(
      fake.userDataPath,
      "chrome-browser",
      profilePathPart(SERVER),
      profilePathPart(USER),
      "profile",
    );
    assert.equal(owner.paths.profile, profileDir);
    assert.deepEqual(launch.argv, chromeLaunchArgs({ profileDir }));
    for (const flag of [
      "--headless=new",
      "--remote-debugging-pipe",
      "--force-device-scale-factor=2",
      "--window-size=1280,800",
      "--disable-backgrounding-occluded-windows",
      "--mute-audio",
      "--no-first-run",
      `--user-data-dir=${profileDir}`,
    ]) {
      assert.ok(launch.argv.includes(flag), flag);
    }
    assert.ok(launch.argv.includes("about:blank"));
    assert.ok(launch.argv.includes("--profile-directory=Default"), "always named, Default if none");
    assert.equal(launch.argv.at(-1), `--user-data-dir=${profileDir}`, "last, for ps parsing");
    assert.ok(!launch.argv.some((arg) => arg.startsWith("--remote-debugging-port")));
    assert.deepEqual(launch.env.sort(), ["HOME", "LOGNAME", "PATH", "SHELL", "USER"]);
    assert.ok(fs.statSync(profileDir).isDirectory());
    assert.match(fs.readFileSync(owner.paths.log, "utf8"), /fake chrome 0 starting/);
    assert.equal((await connection.send("Browser.getVersion")).product, "HeadlessChrome/999.0.0.0");
  });

  it("shares one launch between concurrent callers and stays warm for later ones", async () => {
    const fake = fakeChrome();
    const owner = makeOwner(fake);
    const started = [];
    owner.on("started", (info) => started.push(info));
    const connections = await Promise.all([owner.ensure(), owner.ensure(), owner.ensure()]);
    assert.equal(new Set(connections).size, 1);
    assert.equal(await owner.ensure(), connections[0]);
    assert.equal(fake.launches().length, 1);
    assert.equal(started.length, 1);
    assert.equal(started[0].version.product, "HeadlessChrome/999.0.0.0");
  });

  it("passes the signed-in or recorded --profile-directory", async () => {
    const fake = fakeChrome();
    const owner = makeOwner(fake);
    fs.mkdirSync(path.join(owner.paths.profile, "Profile 1"), { recursive: true });
    fs.mkdirSync(path.join(owner.paths.profile, "Profile 2"));
    fs.writeFileSync(
      path.join(owner.paths.profile, "Local State"),
      JSON.stringify({
        profile: { last_used: "Profile 1", info_cache: { "Profile 1": { user_name: "a@b.com" } } },
      }),
    );
    await owner.ensure();
    assert.ok(fake.launches()[0].argv.includes("--profile-directory=Profile 1"));

    assert.equal(owner.recordProfileDirectory("Profile 2"), "Profile 2");
    assert.throws(() => owner.recordProfileDirectory("../elsewhere"), /Refusing Chrome profile/);
    assert.throws(() => owner.recordProfileDirectory("Profile 9"), /no profile directory/);
    await owner.stop();
    await owner.ensure();
    assert.ok(fake.launches()[1].argv.includes("--profile-directory=Profile 2"));
  });

  it("turns off Chrome's preloading before every launch, keeping its other preferences", async () => {
    const fake = fakeChrome();
    const owner = makeOwner(fake);
    const read = (name) =>
      JSON.parse(fs.readFileSync(path.join(owner.paths.profile, name, "Preferences"), "utf8"));
    await owner.ensure();
    assert.equal(read("Default").net.network_prediction_options, 2, "even on a new profile");
    await owner.stop();
    fs.mkdirSync(path.join(owner.paths.profile, "Profile 1"));
    fs.writeFileSync(
      path.join(owner.paths.profile, "Profile 1", "Preferences"),
      JSON.stringify({ net: { network_prediction_options: 0, other: 1 }, homepage: "x" }),
    );
    owner.recordProfileDirectory("Profile 1");
    await owner.ensure();
    assert.deepEqual(read("Profile 1"), {
      net: { network_prediction_options: 2, other: 1 },
      homepage: "x",
    });
    await owner.stop();
    const elsewhere = path.join(fs.mkdtempSync(path.join(os.tmpdir(), "mac-chrome-prefs-")), "p");
    fs.writeFileSync(elsewhere, "{}");
    fs.rmSync(path.join(owner.paths.profile, "Profile 1", "Preferences"));
    fs.symlinkSync(elsewhere, path.join(owner.paths.profile, "Profile 1", "Preferences"));
    await assert.rejects(owner.ensure(), { reason: "unsafe_path" });
    assert.equal(fs.readFileSync(elsewhere, "utf8"), "{}");
  });

  it("sets an unreadable Preferences file aside rather than overwrite it", async () => {
    const fake = fakeChrome();
    const owner = makeOwner(fake);
    const directory = path.join(owner.paths.profile, "Default");
    fs.mkdirSync(directory, { recursive: true });
    fs.writeFileSync(path.join(directory, "Preferences"), '{"truncated": ');
    await owner.ensure();
    assert.equal(
      fs.readFileSync(path.join(directory, "Preferences.unreadable"), "utf8"),
      '{"truncated": ',
    );
    const written = JSON.parse(fs.readFileSync(path.join(directory, "Preferences"), "utf8"));
    assert.equal(written.net.network_prediction_options, 2);
  });

  it("refuses a profile path through a symlink", async () => {
    const fake = fakeChrome();
    const elsewhere = fs.mkdtempSync(path.join(os.tmpdir(), "mac-chrome-elsewhere-"));
    fs.symlinkSync(elsewhere, path.join(fake.userDataPath, "chrome-browser"));
    const owner = makeOwner(fake);
    await assert.rejects(owner.ensure(), { reason: "unsafe_path" });
    assert.equal(fake.launches().length, 0);
    assert.equal(owner.status().state, MAC_CHROME_STATES.stopped);
  });

  it("fails at once, without retrying, when Chrome isn't installed", async () => {
    const fake = fakeChrome();
    const owner = makeOwner(fake, { executablePath: path.join(fake.userDataPath, "no-chrome") });
    await assert.rejects(owner.ensure(), { reason: "chrome_not_installed" });
    assert.equal(owner.status().state, MAC_CHROME_STATES.stopped);
  });

  it("refuses off macOS", async () => {
    const owner = makeOwner(fakeChrome(), { platform: "linux" });
    await assert.rejects(owner.ensure(), { reason: "unsupported_platform" });
    assert.equal(owner.prelaunch(), false);
  });

  it("pre-launches only a profile that has run before", async () => {
    const fake = fakeChrome();
    const owner = makeOwner(fake);
    assert.equal(owner.prelaunch(), false);
    fs.mkdirSync(owner.paths.profile, { recursive: true });
    fs.writeFileSync(path.join(owner.paths.profile, "Local State"), "{}");
    const started = once(owner, "started");
    assert.equal(owner.prelaunch(), true);
    await started;
    assert.equal(fake.launches().length, 1);
  });
});

describe("macChrome — the pipe launcher", () => {
  it("keeps listening for the child's errors, so a second one can't crash main", async () => {
    const { EventEmitter } = require("node:events");
    const { PassThrough } = require("node:stream");
    const child = new EventEmitter();
    child.pid = 1234;
    child.stdio = [null, null, null, new PassThrough(), new PassThrough()];
    child.kill = () => true;
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "mac-chrome-launcher-"));
    const handle = launchPipeChrome({
      executablePath: "/nonexistent",
      args: [],
      env: {},
      logPath: path.join(dir, "chrome.log"),
      spawnProcess: () => child,
    });
    child.emit("error", Object.assign(new Error("spawn failed"), { code: "ENOENT" }));
    assert.doesNotThrow(() =>
      child.emit("error", Object.assign(new Error("kill failed"), { code: "EPERM" })),
    );
    assert.equal((await handle.exited).error.message, "spawn failed");
    handle.transport.close();
  });
});

describe("macChrome — CDP over the pipe", () => {
  it("routes replies, errors and page-session events end to end", async () => {
    const owner = makeOwner(fakeChrome());
    const connection = await owner.ensure();
    const { targetInfos } = await connection.send("Target.getTargets");
    assert.equal(targetInfos[0].url, "about:blank");
    const session = await connection.attachToTarget(targetInfos[0].targetId);
    const messages = [];
    session.on("message", (_event, method, _params, sessionId) =>
      messages.push([method, sessionId]),
    );
    const answer = await session.sendCommand("Runtime.evaluate", { expression: "1+1" });
    assert.equal(answer.result.value, "ran 1+1");
    assert.deepEqual(messages, [["Runtime.consoleAPICalled", ""]]);

    const split = await connection.send("Fake.split", { repeat: 3 });
    assert.equal(split.text, "héllo ✓".repeat(3));
    await assert.rejects(connection.send("Nope.method"), (error) => error instanceof CdpError);

    const detached = new Promise((resolve) => {
      session.once("detach", (_e, reason) => resolve(reason));
    });
    await connection.send("Fake.detach", { sessionId: session.sessionId });
    assert.equal(await detached, "target_closed");
  });
});

describe("macChrome — crashes and back-off", () => {
  it("restarts a crashed Chrome after the first back-off step, with a new connection", async () => {
    const fake = fakeChrome({ perLaunch: { 0: { crashAfterMs: 50, crashCode: 9 } } });
    const owner = makeOwner(fake);
    const first = await owner.ensure();
    const firstPid = owner.status().pid;
    const exited = await once(owner, "exited");
    assert.deepEqual(exited, { code: 9, signal: null, restartInMs: 30 });
    assert.equal(first.closed, true);
    await assert.rejects(first.send("Browser.getVersion"), /DevTools connection closed/);
    const second = await owner.ensure();
    assert.notEqual(second, first);
    assert.notEqual(owner.status().pid, firstPid);
    assert.equal(fake.launches().length, 2);
  });

  it("backs off 1-2-5… on repeated launch failures, telling waiters why, then recovers", async () => {
    const fake = fakeChrome({
      perLaunch: {
        0: { exitImmediately: 3 },
        1: { exitImmediately: 3 },
        2: { exitImmediately: 3 },
      },
    });
    const owner = makeOwner(fake);
    const delays = [];
    owner.on("launch_failed", ({ restartInMs }) => delays.push(restartInMs));
    const error = await owner.ensure().catch((caught) => caught);
    assert.equal(error.reason, "launch_failed");
    assert.match(error.message, /Chrome exited during startup \(code 3\)/);
    assert.match(error.message, /refusing to start/, "the log tail explains the failure");
    assert.equal(owner.status().state, MAC_CHROME_STATES.restarting);
    await once(owner, "started");
    assert.deepEqual(delays, [30, 60, 90]);
    assert.equal(owner.status().lastError, null);
    assert.equal(fake.launches().length, 4);
  });

  it("resets the back-off after a run of at least a minute", async () => {
    let clock = 0;
    const fake = fakeChrome({
      perLaunch: { 0: { crashAfterMs: 40 }, 1: { crashAfterMs: 120 }, 2: { crashAfterMs: 40 } },
    });
    const owner = makeOwner(fake, { now: () => clock, stableRunMs: 60000 });
    const restarts = [];
    owner.on("exited", ({ restartInMs }) => restarts.push(restartInMs));
    await owner.ensure();
    await once(owner, "exited");
    await once(owner, "started");
    // The second run lasts "a minute" before it crashes.
    clock += 60000;
    await once(owner, "exited");
    await once(owner, "started");
    await once(owner, "exited");
    assert.deepEqual(restarts, [30, 30, 60]);
  });

  it("does not restart after a quit, even with a restart pending", async () => {
    const fake = fakeChrome({ perLaunch: { 0: { crashAfterMs: 30 } } });
    const owner = makeOwner(fake, { restartBackoffMs: [150] });
    await owner.ensure();
    await once(owner, "exited");
    await owner.quit();
    await sleep(250);
    assert.equal(fake.launches().length, 1);
    await assert.rejects(owner.ensure(), { reason: "quitting" });
  });
});

describe("macChrome — stop and quit", () => {
  it("stops with Browser.close and launches again on the next ensure", async () => {
    const fake = fakeChrome();
    const owner = makeOwner(fake);
    await owner.ensure();
    const { pid } = owner.status();
    const stopped = once(owner, "stopped");
    await owner.stop();
    assert.deepEqual(await stopped, { reason: "stopped" });
    assert.equal(await untilGone(pid), true);
    assert.equal(owner.status().state, MAC_CHROME_STATES.stopped);
    await owner.ensure();
    assert.equal(fake.launches().length, 2);
  });

  it("falls back to SIGTERM, then SIGKILL, when Chrome ignores Browser.close", async () => {
    for (const config of [
      { ignoreBrowserClose: true },
      { ignoreBrowserClose: true, ignoreSigterm: true },
    ]) {
      const owner = makeOwner(fakeChrome(config), { stopGraceMs: 100, killGraceMs: 200 });
      // oxlint-disable-next-line no-await-in-loop -- one Chrome per case
      await owner.ensure();
      const { pid } = owner.status();
      // oxlint-disable-next-line no-await-in-loop -- one Chrome per case
      await owner.stop();
      // oxlint-disable-next-line no-await-in-loop -- one Chrome per case
      assert.equal(await untilGone(pid), true, JSON.stringify(config));
    }
  });

  it("rejects waiters of a launch cut short by quit, and stops the Chrome it started", async () => {
    const fake = fakeChrome();
    const owner = makeOwner(fake);
    const waiting = owner.ensure();
    await owner.quit();
    await assert.rejects(waiting, { reason: "quitting" });
    const gone = await Promise.all(fake.launches().map(({ pid }) => untilGone(pid)));
    assert.ok(gone.every(Boolean));
    assert.equal(owner.status().state, MAC_CHROME_STATES.quit);
  });

  it("lets an ensure during a stop wait for it, then relaunch", async () => {
    const fake = fakeChrome();
    const owner = makeOwner(fake);
    await owner.ensure();
    const stopping = owner.stop();
    const again = owner.ensure();
    await stopping;
    await again;
    assert.equal(owner.status().state, MAC_CHROME_STATES.running);
    assert.equal(fake.launches().length, 2);
  });

  it("quits every owner in the registry", async () => {
    const fake = fakeChrome();
    const registry = createMacChromeOwners({
      userDataPath: fake.userDataPath,
      platform: "darwin",
      executablePath: fake.executablePath,
    });
    const first = registry.get({ server: SERVER, user: USER });
    assert.equal(registry.get({ server: SERVER, user: USER }), first);
    const other = registry.get({ server: "https://other.example.com", user: USER });
    assert.notEqual(other, first);
    await Promise.all([first.ensure(), other.ensure()]);
    const pids = registry.all().map((owner) => owner.status().pid);
    await registry.quitAll();
    assert.deepEqual(await Promise.all(pids.map((pid) => untilGone(pid))), [true, true]);
    assert.ok(registry.all().every((owner) => owner.status().state === MAC_CHROME_STATES.quit));
  });
});

describe("macChrome — idle stop", () => {
  it("stops after the idle period with no viewer or action", async () => {
    const owner = makeOwner(fakeChrome(), { idleStopMs: 80 });
    await owner.ensure();
    const { pid } = owner.status();
    assert.deepEqual(await once(owner, "stopped"), { reason: "idle" });
    assert.equal(await untilGone(pid), true);
  });

  it("stays up while held or touched", async () => {
    const owner = makeOwner(fakeChrome(), { idleStopMs: 80 });
    await owner.ensure();
    const release = owner.hold();
    await sleep(200);
    assert.equal(owner.status().state, MAC_CHROME_STATES.running);
    release();
    release();
    for (let step = 0; step < 4; step += 1) {
      // oxlint-disable-next-line no-await-in-loop -- touches spaced across the idle period
      await sleep(40);
      owner.touch();
    }
    assert.equal(owner.status().state, MAC_CHROME_STATES.running);
    assert.deepEqual(await once(owner, "stopped"), { reason: "idle" });
  });
});

describe("macChrome — leftover Chrome", () => {
  it("stops a Chrome an earlier run left on this profile, and nothing else", async () => {
    const fake = fakeChrome();
    const signals = [];
    let alive = true;
    const owner = makeOwner(fake, {
      processCommand: async (pid) => {
        if (pid !== 4242 || !alive) return pid === 5151 ? "/usr/bin/other --user-data-dir=x" : null;
        return `${fake.executablePath} --headless=new about:blank --profile-directory=Default --user-data-dir=${owner.paths.profile}`;
      },
      kill: (pid, signal) => {
        signals.push([pid, signal]);
        alive = false;
      },
    });
    fs.mkdirSync(owner.paths.profile, { recursive: true });
    fs.symlinkSync("mac.local-4242", path.join(owner.paths.profile, "SingletonLock"));
    await owner.stopLeftover();
    assert.deepEqual(signals, [[4242, "SIGTERM"]]);

    fs.unlinkSync(path.join(owner.paths.profile, "SingletonLock"));
    fs.symlinkSync("mac.local-5151", path.join(owner.paths.profile, "SingletonLock"));
    await owner.stopLeftover();
    assert.deepEqual(signals, [[4242, "SIGTERM"]], "another program's pid is left alone");
  });
});

describe("macChrome — paths and profiles", () => {
  it("names profile directories readably and without collisions", () => {
    assert.equal(profilePathPart(SERVER), profilePathPart(SERVER));
    assert.match(profilePathPart(SERVER), /^omnigent\.example\.com-[0-9a-f]{10}$/);
    assert.match(profilePathPart("../../etc"), /^etc-[0-9a-f]{10}$/);
    assert.notEqual(profilePathPart("a/b"), profilePathPart("a-b"));
    assert.throws(() => profilePathPart(""), TypeError);
    const paths = macChromePaths("/data", { server: SERVER, user: USER });
    assert.equal(path.dirname(paths.profile), paths.root);
    assert.ok(paths.root.startsWith(path.join("/data", "chrome-browser")));
  });

  it("finds the signed-in profile a managed sign-in moved into", () => {
    const profileDir = fs.mkdtempSync(path.join(os.tmpdir(), "mac-chrome-profile-"));
    assert.equal(signedInProfileDirectory(profileDir), "Default");
    for (const name of ["Default", "Profile 1", "Profile 3"])
      fs.mkdirSync(path.join(profileDir, name));
    const writeState = (profile) =>
      fs.writeFileSync(path.join(profileDir, "Local State"), JSON.stringify({ profile }));
    writeState({ info_cache: { Default: { user_name: "a@b.com" } } });
    assert.equal(signedInProfileDirectory(profileDir), "Default");
    writeState({
      last_used: "Profile 3",
      info_cache: { "Profile 1": { gaia_id: "1" }, "Profile 3": { user_name: "c@d.com" } },
    });
    assert.equal(signedInProfileDirectory(profileDir), "Profile 3");
    writeState({
      last_used: "Profile 7",
      info_cache: { "Profile 1": { gaia_id: "1" }, "Profile 7": {} },
    });
    assert.equal(signedInProfileDirectory(profileDir), "Profile 1");
  });
});

describe("macChrome — readiness and on-demand launches", () => {
  it("names the Default profile when nothing is recorded, so Chrome opens a tab, not its picker", async () => {
    const fake = fakeChrome();
    const owner = makeOwner(fake);
    // A second, signed-out profile is what makes Chrome show its picker when none is named.
    fs.mkdirSync(path.join(owner.paths.profile, "Profile 2"), { recursive: true });
    fs.writeFileSync(
      path.join(owner.paths.profile, "Local State"),
      JSON.stringify({ profile: { last_used: "Profile 2", info_cache: { "Profile 2": {} } } }),
    );
    await owner.ensure();
    assert.ok(fake.launches()[0].argv.includes("--profile-directory=Default"));
  });

  it("does not report ready when Chrome opened no page", async () => {
    const owner = makeOwner(fakeChrome({ noPageTarget: true }), { restartBackoffMs: [60000] });
    const failed = once(owner, "launch_failed");
    await assert.rejects(owner.ensure(), { reason: "no_page" });
    assert.equal((await failed).error.reason, "no_page");
    assert.notEqual(owner.status().state, MAC_CHROME_STATES.running);
  });

  it("relaunches at once for a caller during back-off instead of waiting it out", async () => {
    const fake = fakeChrome({ perLaunch: { 0: { crashAfterMs: 40 } } });
    const owner = makeOwner(fake, { restartBackoffMs: [5000] });
    await owner.ensure();
    assert.equal((await once(owner, "exited")).restartInMs, 5000);
    const startedAt = Date.now();
    const connection = await owner.ensure();
    assert.ok(Date.now() - startedAt < 2000, `waited ${Date.now() - startedAt} ms`);
    assert.equal(connection.closed, false);
    assert.equal(fake.launches().length, 2);
  });

  it("never hands out a connection whose pipe closed, even while Chrome lingers", async () => {
    const fake = fakeChrome({ ignorePipeClose: true });
    const owner = makeOwner(fake, { killGraceMs: 200 });
    const first = await owner.ensure();
    first.send("Fake.closePipe").catch(() => {});
    await once(first, "close");
    assert.notEqual(owner.status().state, MAC_CHROME_STATES.running);
    const second = await owner.ensure();
    assert.notEqual(second, first);
    assert.equal(second.closed, false);
    assert.equal((await second.send("Browser.getVersion")).product, "HeadlessChrome/999.0.0.0");
    assert.equal(fake.launches().length, 2);
  });

  it("stops a hung launch at once on quit", async () => {
    const fake = fakeChrome({ hangGetVersion: true });
    const owner = makeOwner(fake, { launchTimeoutMs: 10000, killGraceMs: 500 });
    const waiting = owner.ensure();
    while (fake.launches().length === 0) {
      // oxlint-disable-next-line no-await-in-loop -- waits for the fake to start
      await sleep(20);
    }
    const quitStarted = Date.now();
    await owner.quit();
    assert.ok(Date.now() - quitStarted < 2500, `quit took ${Date.now() - quitStarted} ms`);
    await assert.rejects(waiting, { reason: "quitting" });
    assert.equal(await untilGone(fake.launches()[0].pid), true);
  });

  it("stops restarting an unused, crash-looping Chrome once the idle period passes", async () => {
    const fake = fakeChrome({ crashAfterMs: 20 });
    const owner = makeOwner(fake, { restartBackoffMs: [10], idleStopMs: 300 });
    await owner.ensure();
    const stopped = await new Promise((resolve) => {
      owner.on("stopped", resolve);
    });
    assert.deepEqual(stopped, { reason: "idle" });
    const launches = fake.launches().length;
    await sleep(200);
    assert.equal(fake.launches().length, launches, "no launch after the idle stop");
    assert.equal(owner.status().state, MAC_CHROME_STATES.stopped);
  });

  it("treats a clean exit it didn't ask for as a stop, not a crash", async () => {
    const fake = fakeChrome({ perLaunch: { 0: { crashAfterMs: 50, crashCode: 0 } } });
    const owner = makeOwner(fake);
    const crashes = [];
    owner.on("exited", (info) => crashes.push(info));
    await owner.ensure();
    assert.deepEqual(await once(owner, "stopped"), { reason: "exited" });
    await sleep(150);
    assert.deepEqual(crashes, []);
    assert.equal(fake.launches().length, 1);
    assert.equal(owner.status().state, MAC_CHROME_STATES.stopped);
    await owner.ensure();
    assert.equal(fake.launches().length, 2);
  });

  it("keeps a healthy Chrome when a started listener throws", async () => {
    const fake = fakeChrome();
    const owner = makeOwner(fake);
    owner.on("started", () => {
      throw new Error("listener bug");
    });
    const connection = await owner.ensure();
    assert.equal(connection.closed, false);
    assert.equal(owner.status().state, MAC_CHROME_STATES.running);
    assert.equal(fake.launches().length, 1);
  });
});

describe("macChrome — leftover Chrome, exact match", () => {
  it("leaves a Chrome whose --user-data-dir only starts with this profile", async () => {
    const fake = fakeChrome();
    const signals = [];
    const owner = makeOwner(fake, {
      processCommand: async () =>
        `${fake.executablePath} --headless=new about:blank --user-data-dir=${owner.paths.profile} copy`,
      kill: (pid, signal) => signals.push([pid, signal]),
    });
    fs.mkdirSync(owner.paths.profile, { recursive: true });
    fs.symlinkSync("mac.local-4242", path.join(owner.paths.profile, "SingletonLock"));
    await owner.stopLeftover();
    assert.deepEqual(signals, []);
  });

  it("refuses to launch beside a leftover that outlives SIGKILL", async () => {
    const fake = fakeChrome();
    const signals = [];
    const owner = makeOwner(fake, {
      killGraceMs: 150,
      processCommand: async () =>
        `${fake.executablePath} --headless=new about:blank --user-data-dir=${owner.paths.profile}`,
      kill: (pid, signal) => signals.push([pid, signal]),
      restartBackoffMs: [60000],
    });
    fs.mkdirSync(owner.paths.profile, { recursive: true });
    fs.symlinkSync("mac.local-4242", path.join(owner.paths.profile, "SingletonLock"));
    await assert.rejects(owner.ensure(), { reason: "stop_failed" });
    assert.deepEqual(signals, [
      [4242, "SIGTERM"],
      [4242, "SIGKILL"],
    ]);
    assert.equal(fake.launches().length, 0);
  });
});

describe("macChrome — file safety", () => {
  it("refuses a chrome.log that is a symlink, leaving its target alone", async () => {
    const fake = fakeChrome();
    const owner = makeOwner(fake);
    const outside = path.join(fake.userDataPath, "..", "outside.txt");
    fs.writeFileSync(outside, "keep me");
    fs.mkdirSync(owner.paths.profile, { recursive: true });
    fs.symlinkSync(outside, owner.paths.log);
    await assert.rejects(owner.ensure(), { reason: "unsafe_path" });
    assert.equal(fs.readFileSync(outside, "utf8"), "keep me");
    assert.equal(fake.launches().length, 0);
  });

  it("creates userData private and tightens existing profile directories", async () => {
    const fake = fakeChrome();
    const userDataPath = path.join(fake.userDataPath, "fresh");
    const owner = makeOwner(fake, { userDataPath });
    fs.mkdirSync(userDataPath, { mode: 0o700 });
    fs.mkdirSync(owner.paths.root, { recursive: true, mode: 0o755 });
    fs.chmodSync(owner.paths.root, 0o755);
    await owner.ensure();
    assert.equal(fs.statSync(owner.paths.root).mode & 0o777, 0o700);
    assert.equal(fs.statSync(path.join(userDataPath, "chrome-browser")).mode & 0o777, 0o700);

    const missing = path.join(fake.userDataPath, "missing", "userData");
    const second = makeOwner(fake, { userDataPath: missing, server: "https://two.example.com" });
    await second.ensure();
    assert.equal(fs.statSync(missing).mode & 0o777, 0o700);
  });
});

describe("macChrome — sign-in window and reset", () => {
  it("relaunches headed on the start page, then headless once its last page closes", async () => {
    const fake = fakeChrome();
    const owner = makeOwner(fake, { signInGraceMs: 50 });
    await owner.ensure();
    const startUrl = "https://accounts.google.com/";
    const connection = await owner.signInHeaded(startUrl);
    const headed = fake.launches()[1].argv;
    assert.ok(!headed.includes("--headless=new"));
    assert.ok(!headed.some((arg) => arg.startsWith("--force-device-scale-factor")));
    // Chrome's start page is the argument just before the profile flags.
    assert.equal(headed.at(-3), startUrl);
    assert.ok(!headed.includes("about:blank"));
    assert.equal(owner.status().headed, true);

    const stopped = once(owner, "stopped");
    await connection.send("Fake.closeAllPages");
    assert.deepEqual(await stopped, { reason: "signed_in" });
    await owner.ensure();
    const after = fake.launches()[2].argv;
    assert.ok(after.includes("--headless=new"));
    assert.ok(after.includes("about:blank"));
    assert.equal(owner.status().headed, false);
  });

  it("opens only https sign-in pages", async () => {
    const owner = makeOwner(fakeChrome());
    for (const url of [
      "http://example.com/",
      "file:///etc/passwd",
      "javascript:alert(1)",
      "nope",
    ]) {
      // oxlint-disable-next-line no-await-in-loop -- one refusal per case
      await assert.rejects(owner.signInHeaded(url), { reason: "invalid_url" }, url);
    }
  });

  it("reset stops Chrome and deletes the shared profile", async () => {
    const fake = fakeChrome();
    const owner = makeOwner(fake);
    await owner.ensure();
    const { pid } = owner.status();
    fs.mkdirSync(path.join(owner.paths.profile, "Default"), { recursive: true });
    fs.writeFileSync(path.join(owner.paths.profile, "Default", "Cookies"), "secret");
    owner.recordProfileDirectory("Default");
    await owner.reset();
    assert.equal(await untilGone(pid), true);
    assert.equal(fs.existsSync(owner.paths.profile), false);
    assert.equal(fs.existsSync(owner.paths.meta), false);
    await owner.ensure();
    assert.equal(fs.existsSync(path.join(owner.paths.profile, "Default", "Cookies")), false);
  });

  it("reset refuses a profile reached through a symlink, deleting nothing", async () => {
    const fake = fakeChrome();
    const owner = makeOwner(fake);
    const elsewhere = fs.mkdtempSync(path.join(os.tmpdir(), "mac-chrome-reset-"));
    fs.writeFileSync(path.join(elsewhere, "keep"), "x");
    fs.mkdirSync(owner.paths.root, { recursive: true });
    fs.symlinkSync(elsewhere, owner.paths.profile);
    await assert.rejects(owner.reset(), { reason: "unsafe_path" });
    assert.equal(fs.readFileSync(path.join(elsewhere, "keep"), "utf8"), "x");
  });
});

describe("macChrome — sign-in window lifetime", () => {
  it("keeps the window through a managed sign-in's hand-off to a new profile's window", async () => {
    const fake = fakeChrome();
    const owner = makeOwner(fake, { signInGraceMs: 300 });
    const connection = await owner.signInHeaded("https://accounts.google.com/");
    const stops = [];
    owner.on("stopped", (event) => stops.push(event));
    await connection.send("Fake.closeAllPages", { reopenAfterMs: 100 });
    await sleep(600);
    assert.deepEqual(stops, []);
    assert.equal(owner.status().state, MAC_CHROME_STATES.running);
    assert.equal(owner.status().headed, true);
    const stopped = once(owner, "stopped");
    await connection.send("Fake.closeAllPages");
    assert.deepEqual(await stopped, { reason: "signed_in" });
  });

  it("sees a window closed before discovery answered", async () => {
    const owner = makeOwner(fakeChrome({ perLaunch: { 0: { closeBeforeDiscover: true } } }), {
      signInGraceMs: 50,
    });
    const stopped = once(owner, "stopped");
    await owner.signInHeaded("https://accounts.google.com/");
    assert.deepEqual(await stopped, { reason: "signed_in" });
  });

  it("refuses everyone but the sign-in itself while the window is up", async () => {
    const fake = fakeChrome();
    const owner = makeOwner(fake, { signInGraceMs: 50 });
    const signingIn = owner.signInHeaded("https://accounts.google.com/");
    await sleep(0);
    await assert.rejects(owner.ensure(), { reason: "signing_in" });
    const connection = await signingIn;
    await assert.rejects(owner.ensure(), { reason: "signing_in" });
    assert.equal(owner.prelaunch(), false, "no profile has run before here");
    const stopped = once(owner, "stopped");
    await connection.send("Fake.closeAllPages");
    await stopped;
    const headless = await owner.ensure();
    assert.notEqual(headless, connection);
    assert.equal(owner.status().headed, false);
    assert.equal(fake.launches().length, 2);
  });

  it("holds Chrome for the window's lifetime, so the idle stop doesn't close it", async () => {
    const owner = makeOwner(fakeChrome(), { idleStopMs: 80, signInGraceMs: 50 });
    const connection = await owner.signInHeaded("https://accounts.google.com/");
    await sleep(300);
    assert.equal(owner.status().state, MAC_CHROME_STATES.running);
    const stopped = once(owner, "stopped");
    await connection.send("Fake.closeAllPages");
    assert.deepEqual(await stopped, { reason: "signed_in" });
  });
});

describe("macChrome — back-off with retrying callers", () => {
  it("lets a caller skip one wait, then fails fast instead of launching in a loop", async () => {
    const fake = fakeChrome({ exitImmediately: 3 });
    const owner = makeOwner(fake, { restartBackoffMs: [250, 500] });
    const reasons = [];
    const deadline = Date.now() + 700;
    while (Date.now() < deadline) {
      // oxlint-disable-next-line no-await-in-loop -- a caller retrying every 20 ms
      const error = await owner.ensure().then(
        () => null,
        (caught) => caught,
      );
      if (error) reasons.push(error.reason);
      // oxlint-disable-next-line no-await-in-loop -- a caller retrying every 20 ms
      await sleep(20);
    }
    const launches = fake.launches().length;
    // The first launch, one skipped wait, then only the back-off's own restarts.
    assert.ok(launches <= 4, `${launches} launches`);
    assert.ok(reasons.includes("restarting"));
    const restarting = await owner.ensure().catch((caught) => caught);
    if (restarting?.reason === "restarting") assert.ok(restarting.restartInMs > 0);
  });

  it("tells a waiting caller when Chrome tries again, rather than relaunching a crash loop for it", async () => {
    const fake = fakeChrome({ crashAfterMs: 30 });
    const owner = makeOwner(fake, { restartBackoffMs: [400] });
    await owner.ensure();
    await once(owner, "exited");
    // The first wait after a run may be skipped.
    await owner.ensure();
    await once(owner, "exited");
    const error = await owner.ensure().catch((caught) => caught);
    assert.equal(error?.reason, "restarting");
    assert.ok(error.restartInMs > 0 && error.restartInMs <= 400);
    assert.equal(fake.launches().length, 2);
  });
});

describe("macChrome — reset, thoroughly", () => {
  it("stops a Chrome an earlier run left on the profile, and removes chrome.log", async () => {
    const fake = fakeChrome();
    const signals = [];
    let alive = true;
    const owner = makeOwner(fake, {
      killGraceMs: 150,
      processCommand: async () =>
        alive
          ? `${fake.executablePath} --headless=new about:blank --user-data-dir=${owner.paths.profile}`
          : null,
      kill: (pid, signal) => {
        signals.push([pid, signal]);
        alive = false;
      },
    });
    fs.mkdirSync(owner.paths.profile, { recursive: true });
    fs.symlinkSync("mac.local-4242", path.join(owner.paths.profile, "SingletonLock"));
    fs.writeFileSync(owner.paths.log, "launch failed at https://private.example/");
    await owner.reset();
    assert.deepEqual(signals, [[4242, "SIGTERM"]]);
    assert.equal(fs.existsSync(owner.paths.profile), false);
    assert.equal(fs.existsSync(owner.paths.log), false);
  });
});

describe("macChrome — sign-in and reset races", () => {
  it("refuses an ensure() queued behind a stop that a sign-in then rides on", async () => {
    const fake = fakeChrome();
    const owner = makeOwner(fake, { signInGraceMs: 50 });
    await owner.ensure();
    const stopping = owner.stop();
    const queued = owner.ensure();
    const signingIn = owner.signInHeaded("https://accounts.google.com/");
    await stopping;
    await assert.rejects(queued, { reason: "signing_in" });
    const connection = await signingIn;
    assert.equal(owner.status().headed, true);
    assert.equal(fake.launches().length, 2, "only the sign-in window launched");
    const stopped = once(owner, "stopped");
    await connection.send("Fake.closeAllPages");
    await stopped;
  });

  it("starts an ensure() queued behind a reset only after the profile is gone", async () => {
    const fake = fakeChrome();
    let checks = 0;
    const owner = makeOwner(fake, {
      // The reset's look for a leftover Chrome is slow (ps), the queued launch's is not.
      processCommand: async () => {
        checks += 1;
        if (checks === 1) await sleep(300);
        return null;
      },
    });
    await owner.ensure();
    fs.writeFileSync(path.join(owner.paths.profile, "Cookies"), "old sign-in");
    fs.symlinkSync("mac.local-4242", path.join(owner.paths.profile, "SingletonLock"));
    const resetting = owner.reset();
    const queued = owner.ensure();
    await resetting;
    await queued;
    const relaunch = fake.launches()[1];
    assert.ok(relaunch, "relaunched after the reset");
    assert.equal(relaunch.profileEntries.includes("Cookies"), false, "launched on the old profile");
  });
});
