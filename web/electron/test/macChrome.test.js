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
    assert.equal(launch.argv.at(-1), "about:blank");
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
    assert.deepEqual(messages, [["Runtime.consoleAPICalled", session.sessionId]]);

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
        return `${fake.executablePath} --headless=new --user-data-dir=${owner.paths.profile} about:blank`;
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
    assert.equal(signedInProfileDirectory(profileDir), null);
    for (const name of ["Default", "Profile 1", "Profile 3"])
      fs.mkdirSync(path.join(profileDir, name));
    const writeState = (profile) =>
      fs.writeFileSync(path.join(profileDir, "Local State"), JSON.stringify({ profile }));
    writeState({ info_cache: { Default: { user_name: "a@b.com" } } });
    assert.equal(signedInProfileDirectory(profileDir), null, "Default needs no flag");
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
