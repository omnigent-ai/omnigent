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
  readLogTail,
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

/** Wait until `condition()` holds, up to `ms`; whether it did. */
async function until(condition, ms = 5000) {
  const deadline = Date.now() + ms;
  // oxlint-disable-next-line no-await-in-loop -- polls an owner's state
  while (!condition() && Date.now() < deadline) await sleep(10);
  return condition();
}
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

describe("macChrome — Chrome's log", () => {
  it("reads only the end of a large log", (t) => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "mac-chrome-log-"));
    t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
    const log = path.join(dir, "chrome.log");
    fs.writeFileSync(log, `${"x".repeat(8 * 1024 * 1024)}\n[last] Chrome said why it stopped ✓\n`);
    const whole = t.mock.method(fs, "readFileSync");
    const tail = readLogTail(log);
    assert.equal(whole.mock.callCount(), 0, "the whole log isn't read");
    assert.ok(tail.endsWith("[last] Chrome said why it stopped ✓"), tail.slice(-60));
    assert.ok(tail.length <= 600);
    assert.equal(readLogTail(path.join(dir, "missing.log")), "");
  });
});

describe("macChrome — launch", () => {
  it("starts Chrome headless on a pipe at 2x, on the shared profile, with a minimal environment", async () => {
    const fake = fakeChrome();
    const owner = makeOwner(fake);
    const connection = await owner.ensure();
    assert.equal(owner.state, MAC_CHROME_STATES.running);
    const [launch] = fake.launches();
    const userDataDir = path.join(
      fake.userDataPath,
      "chrome-browser",
      profilePathPart(SERVER),
      profilePathPart(USER),
      "profile",
    );
    assert.equal(owner.paths.profile, userDataDir);
    assert.deepEqual(launch.argv, chromeLaunchArgs({ userDataDir }));
    for (const flag of [
      "--headless=new",
      "--remote-debugging-pipe",
      "--force-device-scale-factor=2",
      "--window-size=1280,800",
      "--disable-backgrounding-occluded-windows",
      "--mute-audio",
      "--no-first-run",
      "about:blank",
      "--profile-directory=Default",
      `--user-data-dir=${userDataDir}`,
    ]) {
      assert.ok(launch.argv.includes(flag), flag);
    }
    assert.ok(!launch.argv.some((arg) => arg.startsWith("--remote-debugging-port")));
    assert.deepEqual(launch.env.sort(), ["HOME", "LOGNAME", "PATH", "SHELL", "USER"]);
    assert.ok(fs.statSync(userDataDir).isDirectory());
    assert.match(fs.readFileSync(owner.paths.log, "utf8"), /fake chrome 0 starting/);
    assert.equal((await connection.send("Browser.getVersion")).product, "HeadlessChrome/999.0.0.0");
  });

  it("shares one launch between concurrent callers and stays warm for later ones", async () => {
    const fake = fakeChrome();
    const owner = makeOwner(fake);
    const connections = await Promise.all([owner.ensure(), owner.ensure(), owner.ensure()]);
    assert.equal(new Set(connections).size, 1);
    assert.equal(await owner.ensure(), connections[0]);
    assert.equal(fake.launches().length, 1);
  });

  it("passes the signed-in profile Local State names as --profile-directory", async () => {
    const fake = fakeChrome();
    const owner = makeOwner(fake);
    fs.mkdirSync(path.join(owner.paths.profile, "Profile 1"), { recursive: true });
    fs.writeFileSync(
      path.join(owner.paths.profile, "Local State"),
      JSON.stringify({
        profile: { last_used: "Profile 1", info_cache: { "Profile 1": { user_name: "a@b.com" } } },
      }),
    );
    await owner.ensure();
    assert.ok(fake.launches()[0].argv.includes("--profile-directory=Profile 1"));
  });

  it("names the Default profile when none is signed in, so Chrome opens a tab, not its picker", async () => {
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
    const owner = makeOwner(fakeChrome({ noPageTarget: true }));
    await assert.rejects(owner.ensure(), { reason: "no_page" });
    assert.equal(owner.state, MAC_CHROME_STATES.stopped);
  });

  it("refuses a profile path through a symlink", async () => {
    const fake = fakeChrome();
    const elsewhere = fs.mkdtempSync(path.join(os.tmpdir(), "mac-chrome-elsewhere-"));
    fs.symlinkSync(elsewhere, path.join(fake.userDataPath, "chrome-browser"));
    const owner = makeOwner(fake);
    await assert.rejects(owner.ensure(), { reason: "unsafe_path" });
    assert.equal(fake.launches().length, 0);
    assert.equal(owner.state, MAC_CHROME_STATES.stopped);
  });

  it("fails at once, every time, without a back-off, when Chrome isn't installed", async () => {
    const fake = fakeChrome();
    const owner = makeOwner(fake, { executablePath: path.join(fake.userDataPath, "no-chrome") });
    await assert.rejects(owner.ensure(), { reason: "chrome_not_installed" });
    await assert.rejects(owner.ensure(), { reason: "chrome_not_installed" });
    assert.equal(owner.state, MAC_CHROME_STATES.stopped);
  });

  it("refuses off macOS", async () => {
    const owner = makeOwner(fakeChrome(), { platform: "linux" });
    await assert.rejects(owner.ensure(), { reason: "unsupported_platform" });
  });
});

describe("macChrome — preferences", () => {
  const readPreferences = (owner, name) =>
    JSON.parse(fs.readFileSync(path.join(owner.paths.profile, name, "Preferences"), "utf8"));

  it("turns off Chrome's preloading before every launch, keeping its other preferences", async () => {
    const fake = fakeChrome();
    const owner = makeOwner(fake);
    await owner.ensure();
    assert.equal(
      readPreferences(owner, "Default").net.network_prediction_options,
      2,
      "new profile",
    );
    await owner.stop();
    fs.mkdirSync(path.join(owner.paths.profile, "Profile 1"));
    fs.writeFileSync(
      path.join(owner.paths.profile, "Profile 1", "Preferences"),
      JSON.stringify({ net: { network_prediction_options: 0, other: 1 }, homepage: "x" }),
    );
    fs.writeFileSync(
      path.join(owner.paths.profile, "Local State"),
      JSON.stringify({ profile: { info_cache: { "Profile 1": { gaia_id: "1" } } } }),
    );
    await owner.ensure();
    assert.deepEqual(readPreferences(owner, "Profile 1"), {
      net: { network_prediction_options: 2, other: 1 },
      homepage: "x",
    });
  });

  it("refuses a dangling Preferences or profile-directory link, not just a live one", async () => {
    for (const [entry, name] of [
      ["Preferences", "Default/Preferences"],
      ["directory", "Default"],
    ]) {
      const owner = makeOwner(fakeChrome());
      fs.mkdirSync(path.join(owner.paths.profile, "Default"), { recursive: true });
      if (entry === "directory")
        fs.rmSync(path.join(owner.paths.profile, "Default"), { recursive: true });
      fs.symlinkSync(
        path.join(os.tmpdir(), `mac-chrome-nowhere-${process.pid}-${entry}`),
        path.join(owner.paths.profile, name),
      );
      // oxlint-disable-next-line no-await-in-loop -- one owner per case
      await assert.rejects(owner.ensure(), { reason: "unsafe_path" }, entry);
    }
  });

  it("refuses a Preferences file that is a symlink, leaving its target alone", async () => {
    const owner = makeOwner(fakeChrome());
    const elsewhere = path.join(fs.mkdtempSync(path.join(os.tmpdir(), "mac-chrome-prefs-")), "p");
    fs.writeFileSync(elsewhere, "{}");
    fs.mkdirSync(path.join(owner.paths.profile, "Default"), { recursive: true });
    fs.symlinkSync(elsewhere, path.join(owner.paths.profile, "Default", "Preferences"));
    await assert.rejects(owner.ensure(), { reason: "unsafe_path" });
    assert.equal(fs.readFileSync(elsewhere, "utf8"), "{}");
  });

  it("sets an unparseable Preferences file aside rather than overwrite it", async () => {
    const owner = makeOwner(fakeChrome());
    const directory = path.join(owner.paths.profile, "Default");
    fs.mkdirSync(directory, { recursive: true });
    fs.writeFileSync(path.join(directory, "Preferences"), '{"truncated": ');
    await owner.ensure();
    assert.equal(
      fs.readFileSync(path.join(directory, "Preferences.unreadable"), "utf8"),
      '{"truncated": ',
    );
    assert.equal(readPreferences(owner, "Default").net.network_prediction_options, 2);
  });

  it(
    "won't start Chrome on a Preferences file it can't read, and leaves it as it was",
    { skip: process.getuid?.() === 0 && "root reads every file" },
    async () => {
      const fake = fakeChrome();
      const owner = makeOwner(fake);
      const file = path.join(owner.paths.profile, "Default", "Preferences");
      fs.mkdirSync(path.dirname(file), { recursive: true });
      fs.writeFileSync(file, '{"homepage": "kept"}');
      fs.chmodSync(file, 0o000);
      try {
        await assert.rejects(owner.ensure(), { reason: "launch_failed", message: /EACCES/ });
        assert.equal(fake.launches().length, 0);
      } finally {
        fs.chmodSync(file, 0o600);
      }
      assert.equal(fs.readFileSync(file, "utf8"), '{"homepage": "kept"}');
    },
  );
});

describe("macChrome — Local Network Access", () => {
  it("launches with Chrome's Local Network Access checks left on", async () => {
    const fake = fakeChrome();
    const owner = makeOwner(fake);
    fs.mkdirSync(owner.paths.profile, { recursive: true });
    // As if someone turned them off in chrome://flags in the sign-in window.
    fs.writeFileSync(
      path.join(owner.paths.profile, "Local State"),
      JSON.stringify({
        browser: {
          enabled_labs_experiments: [
            "local-network-access-check@2",
            "private-network-access-send-preflights@2",
            "block-insecure-private-network-requests@2",
            "smooth-scrolling@1",
          ],
          other: true,
        },
        profile: { last_used: "Default" },
      }),
    );
    await owner.ensure();
    const state = JSON.parse(
      fs.readFileSync(path.join(owner.paths.profile, "Local State"), "utf8"),
    );
    assert.deepEqual(state.browser.enabled_labs_experiments, ["smooth-scrolling@1"]);
    assert.equal(state.browser.other, true);
    assert.deepEqual(state.profile, { last_used: "Default" });
    const [launch] = fake.launches();
    assert.ok(
      !launch.argv.some((arg) => /disable-features|LocalNetwork|PrivateNetwork/i.test(arg)),
      launch.argv.join(" "),
    );
  });

  it("refuses a Local State that is a symlink, leaving its target alone", async () => {
    const owner = makeOwner(fakeChrome());
    const elsewhere = path.join(fs.mkdtempSync(path.join(os.tmpdir(), "mac-chrome-state-")), "s");
    fs.writeFileSync(elsewhere, "{}");
    fs.mkdirSync(owner.paths.profile, { recursive: true });
    fs.symlinkSync(elsewhere, path.join(owner.paths.profile, "Local State"));
    await assert.rejects(owner.ensure(), { reason: "unsafe_path" });
    assert.equal(fs.readFileSync(elsewhere, "utf8"), "{}");
  });
});

/**
 * A launcher whose Chrome is in-process and scripted: it answers readiness, and its exit and
 * pipe are the test's to end, in either order.
 */
function scriptedLauncher(script = () => ({})) {
  const chrome = { handles: [] };
  const launcher = () => {
    // Per launch: `hangReadiness` answers nothing, `closeAfterReady` closes the pipe with its
    // last readiness reply, `killExits` exits when killed (else kills do nothing).
    const { hangReadiness, closeAfterReady, killExits } = script(chrome.handles.length);
    let onMessage = () => {};
    const closeListeners = [];
    let exit;
    const exited = new Promise((resolve) => {
      exit = resolve;
    });
    const transport = {
      send: (text) => {
        const { id, method } = JSON.parse(text);
        if (hangReadiness) return;
        const result =
          method === "Target.getTargets"
            ? { targetInfos: [{ targetId: "T1", type: "page", url: "about:blank" }] }
            : {};
        setImmediate(() => {
          onMessage(JSON.stringify({ id, result }));
          if (closeAfterReady && method === "Target.getTargets") transport.close();
        });
      },
      close: () => {
        for (const listener of closeListeners.splice(0)) listener("closed");
      },
      onMessage: (listener) => {
        onMessage = listener;
      },
      onClose: (listener) => closeListeners.push(listener),
    };
    const handle = {
      pid: 4242,
      transport,
      exited,
      exit,
      kill: () => {
        if (killExits) exit({ code: null, signal: "SIGKILL" });
        return true;
      },
    };
    chrome.handles.push(handle);
    return handle;
  };
  return { chrome, launcher };
}

describe("macChrome — shutdown keeps its promises", () => {
  it("never relaunches on, or deletes, a profile a Chrome that outlived SIGKILL still holds", async () => {
    const fake = fakeChrome();
    const { chrome, launcher } = scriptedLauncher();
    const owner = makeOwner(fake, { launcher, stopGraceMs: 50, killGraceMs: 50 });
    await owner.ensure();
    fs.writeFileSync(path.join(owner.paths.profile, "Cookies"), "signed in");
    // Its kills do nothing: it doesn't exit.
    await assert.rejects(owner.stop(), { reason: "stop_failed" });
    await assert.rejects(owner.ensure(), { reason: "stop_failed" });
    await assert.rejects(owner.reset(), { reason: "stop_failed" });
    assert.equal(fs.readFileSync(path.join(owner.paths.profile, "Cookies"), "utf8"), "signed in");
    assert.equal(chrome.handles.length, 1, "nothing launched beside it");
    // Once it has really exited, the profile is free again.
    chrome.handles[0].exit({ code: 0, signal: null });
    await sleep(10);
    await owner.ensure();
    assert.equal(chrome.handles.length, 2);
  });

  it("holds the profile for a Chrome that failed to start and won't exit", async () => {
    const fake = fakeChrome();
    const { chrome, launcher } = scriptedLauncher((n) => ({ hangReadiness: n === 0 }));
    const owner = makeOwner(fake, {
      launcher,
      launchTimeoutMs: 50,
      stopGraceMs: 50,
      killGraceMs: 50,
    });
    await assert.rejects(owner.ensure(), { reason: "launch_failed" });
    fs.writeFileSync(path.join(owner.paths.profile, "Cookies"), "signed in");
    await sleep(100);
    // It outlived its kills: nothing deletes the profile or launches beside it.
    await assert.rejects(owner.reset(), { reason: "stop_failed" });
    await assert.rejects(owner.ensure(), { reason: "stop_failed" });
    assert.equal(fs.readFileSync(path.join(owner.paths.profile, "Cookies"), "utf8"), "signed in");
    assert.equal(chrome.handles.length, 1);
    chrome.handles[0].exit({ code: null, signal: "SIGKILL" });
    await sleep(10);
    await owner.ensure();
    assert.equal(chrome.handles.length, 2, "a new Chrome once it really exited");
  });

  it("never hands out a connection whose pipe closed with its last readiness reply", async () => {
    const fake = fakeChrome();
    const { chrome, launcher } = scriptedLauncher((n) => ({
      closeAfterReady: n === 0,
      killExits: true,
    }));
    const owner = makeOwner(fake, { launcher, stopGraceMs: 50, killGraceMs: 50 });
    await assert.rejects(owner.ensure(), {
      reason: "launch_failed",
      message: /closed its DevTools pipe/,
    });
    assert.notEqual(owner.state, MAC_CHROME_STATES.running);
    await sleep(60);
    // Later callers aren't stranded: the next launch is a working one.
    const connection = await owner.ensure();
    assert.equal(connection.closed, false);
    assert.equal(chrome.handles.length, 2);
  });

  it("stays quit when a listener quits as a crashed Chrome's connection closes", async () => {
    const fake = fakeChrome();
    const { chrome, launcher } = scriptedLauncher();
    const owner = makeOwner(fake, { launcher, stableRunMs: 0 });
    const connection = await owner.ensure();
    let quitting = null;
    connection.once("close", () => {
      quitting = owner.quit();
    });
    // A waiting caller, which the exit would otherwise relaunch Chrome for.
    owner.nextReady();
    // The exit arrives before the pipe's end.
    chrome.handles[0].exit({ code: 9, signal: null });
    await sleep(10);
    await quitting;
    assert.equal(owner.state, MAC_CHROME_STATES.quit);
    await assert.rejects(owner.ensure(), { reason: "quitting" });
    assert.equal(chrome.handles.length, 1, "no Chrome launched after the quit");
  });

  it("quits every owner, refusing new ones once quitting starts", async () => {
    const fake = fakeChrome();
    const registry = createMacChromeOwners({
      userDataPath: fake.userDataPath,
      platform: "darwin",
      executablePath: fake.executablePath,
    });
    const first = registry.get({ server: SERVER, user: USER });
    await first.ensure();
    const quitting = registry.quitAll();
    assert.throws(() => registry.get({ server: "https://late.example.com", user: USER }), {
      reason: "quitting",
    });
    await quitting;
    assert.equal(first.state, MAC_CHROME_STATES.quit);
  });
});

describe("macChrome — file writes", () => {
  it("never writes through a planted temp-file link, and leaves no temp files", async () => {
    const owner = makeOwner(fakeChrome());
    const victim = path.join(fs.mkdtempSync(path.join(os.tmpdir(), "mac-chrome-victim-")), "v");
    fs.writeFileSync(victim, "untouched");
    const directory = path.join(owner.paths.profile, "Default");
    fs.mkdirSync(directory, { recursive: true });
    // The old temp name was predictable: Electron main's pid.
    fs.symlinkSync(victim, path.join(directory, `Preferences.${process.pid}.tmp`));
    await owner.ensure();
    assert.equal(fs.readFileSync(victim, "utf8"), "untouched");
    const prefs = path.join(directory, "Preferences");
    assert.equal(fs.lstatSync(prefs).isSymbolicLink(), false);
    assert.equal(JSON.parse(fs.readFileSync(prefs, "utf8")).net.network_prediction_options, 2);
    const strays = fs.readdirSync(directory).filter((name) => name.endsWith(".tmp"));
    assert.deepEqual(strays, [`Preferences.${process.pid}.tmp`], "only the planted one");
  });

  it("drops a site's local-network grant before each launch, keeping other site settings", async () => {
    const owner = makeOwner(fakeChrome());
    const directory = path.join(owner.paths.profile, "Default");
    fs.mkdirSync(directory, { recursive: true });
    const site = { "https://site.example,*": { setting: 1 } };
    fs.writeFileSync(
      path.join(directory, "Preferences"),
      JSON.stringify({
        net: { network_prediction_options: 2 },
        profile: {
          name: "kept",
          content_settings: {
            exceptions: {
              local_network: site,
              loopback_network: site,
              local_network_access: site,
              geolocation: site,
            },
          },
        },
      }),
    );
    await owner.ensure();
    const written = JSON.parse(fs.readFileSync(path.join(directory, "Preferences"), "utf8"));
    assert.deepEqual(written.profile.content_settings.exceptions, { geolocation: site });
    assert.equal(written.profile.name, "kept");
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

  it("keeps a running Chrome owned through a later error, until it really exits", async () => {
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
    child.emit("spawn");
    // A failed kill (EPERM) on a running Chrome isn't its exit.
    child.emit("error", Object.assign(new Error("kill failed"), { code: "EPERM" }));
    const early = await Promise.race([handle.exited, sleep(50).then(() => "still running")]);
    assert.equal(early, "still running");
    child.emit("exit", 0, null);
    assert.deepEqual(await handle.exited, { code: 0, signal: null });
    handle.transport.close();
  });

  it("keeps the previous run's log, so a crash's stderr survives the relaunch", async () => {
    const owner = makeOwner(fakeChrome());
    await owner.ensure();
    await owner.stop();
    await owner.ensure();
    assert.match(fs.readFileSync(`${owner.paths.log}.1`, "utf8"), /fake chrome 0 starting/);
    assert.match(fs.readFileSync(owner.paths.log, "utf8"), /fake chrome 1 starting/);
  });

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
  it("launches a crashed Chrome again on the next use, with a new connection, and logs why", async () => {
    const logs = [];
    const fake = fakeChrome({ perLaunch: { 0: { crashAfterMs: 50, crashCode: 9 } } });
    const owner = makeOwner(fake, { stableRunMs: 0, log: (line) => logs.push(line) });
    const first = await owner.ensure();
    assert.ok(await until(() => owner.state === MAC_CHROME_STATES.stopped));
    assert.equal(first.closed, true);
    await assert.rejects(first.send("Browser.getVersion"), /DevTools connection closed/);
    assert.equal(fake.launches().length, 1, "nothing relaunches it on its own");
    const second = await owner.ensure();
    assert.notEqual(second, first);
    assert.equal(fake.launches().length, 2);
    const crash = logs.find((line) => line.includes("exited unexpectedly (code 9)"));
    assert.match(crash, /fake chrome 0 starting/, "with the crashed run's stderr");
  });

  it("backs off 1-2-5… on repeated failures, refusing with the cause meanwhile, then recovers", async () => {
    let clock = 0;
    const fake = fakeChrome({
      perLaunch: {
        0: { exitImmediately: 3 },
        1: { exitImmediately: 3 },
        2: { exitImmediately: 3 },
      },
    });
    const owner = makeOwner(fake, { now: () => clock });
    const first = await owner.ensure().catch((caught) => caught);
    assert.equal(first.reason, "launch_failed");
    assert.match(first.message, /Chrome exited during startup \(code 3\)/);
    assert.match(first.message, /refusing to start/, "the log tail explains the failure");
    for (const waitMs of [30, 60, 90]) {
      // oxlint-disable-next-line no-await-in-loop -- one back-off step at a time
      const refused = await owner.ensure().catch((caught) => caught);
      assert.equal(refused.reason, "restarting");
      assert.equal(refused.restartInMs, waitMs);
      assert.equal(refused.causeReason, "launch_failed");
      assert.match(refused.message, /Chrome exited during startup/, "says why");
      clock += waitMs;
      // oxlint-disable-next-line no-await-in-loop -- one back-off step at a time
      if (waitMs < 90) await assert.rejects(owner.ensure(), { reason: "launch_failed" });
    }
    const connection = await owner.ensure();
    assert.equal(connection.closed, false);
    assert.equal(fake.launches().length, 4);
  });

  it("relaunches at once after a stable run's crash, and backs off after a short one", async () => {
    let clock = 0;
    const fake = fakeChrome({ perLaunch: { 0: { crashAfterMs: 60 }, 1: { crashAfterMs: 60 } } });
    const owner = makeOwner(fake, { now: () => clock, stableRunMs: 60000 });
    await owner.ensure();
    clock += 60000;
    assert.ok(await until(() => owner.state === MAC_CHROME_STATES.stopped));
    await owner.ensure();
    assert.equal(fake.launches().length, 2, "a minute's run: no wait");
    assert.ok(await until(() => owner.state === MAC_CHROME_STATES.stopped));
    const refused = await owner.ensure().catch((caught) => caught);
    assert.equal(refused.reason, "restarting");
    assert.equal(refused.causeReason, "chrome_exited");
    assert.equal(refused.restartInMs, 30);
  });

  it("gives a caller waiting on a dying Chrome a new one, after a stable run", async () => {
    const fake = fakeChrome({ ignorePipeClose: true });
    const owner = makeOwner(fake, { killGraceMs: 200, stableRunMs: 0 });
    const first = await owner.ensure();
    first.send("Fake.closePipe").catch(() => {});
    await once(first, "close");
    assert.equal(owner.state, MAC_CHROME_STATES.exiting);
    const second = await owner.ensure();
    assert.notEqual(second, first);
    assert.equal((await second.send("Browser.getVersion")).product, "HeadlessChrome/999.0.0.0");
    assert.equal(fake.launches().length, 2);
  });

  it("tells a caller waiting on a Chrome that died young to wait out the back-off", async () => {
    const fake = fakeChrome({ ignorePipeClose: true });
    const owner = makeOwner(fake, { killGraceMs: 200, stableRunMs: 60000 });
    const first = await owner.ensure();
    first.send("Fake.closePipe").catch(() => {});
    await once(first, "close");
    const refused = await owner.ensure().catch((caught) => caught);
    assert.equal(refused.reason, "restarting");
    assert.equal(refused.causeReason, "chrome_exited");
    assert.equal(fake.launches().length, 1);
  });

  it("treats a clean exit it didn't ask for as a stop, not a crash", async () => {
    const fake = fakeChrome({ perLaunch: { 0: { crashAfterMs: 50, crashCode: 0 } } });
    const owner = makeOwner(fake, { stableRunMs: 60000 });
    await owner.ensure();
    assert.ok(await until(() => owner.state === MAC_CHROME_STATES.stopped));
    assert.equal(owner.failure, null);
    await owner.ensure();
    assert.equal(fake.launches().length, 2);
  });

  it("does not launch again after a quit", async () => {
    const fake = fakeChrome({ perLaunch: { 0: { crashAfterMs: 30 } } });
    const owner = makeOwner(fake);
    await owner.ensure();
    assert.ok(await until(() => owner.state === MAC_CHROME_STATES.stopped));
    await owner.quit();
    await assert.rejects(owner.ensure(), { reason: "quitting" });
    assert.equal(fake.launches().length, 1);
  });
});

describe("macChrome — stop and quit", () => {
  it("stops with Browser.close and launches again on the next ensure", async () => {
    const fake = fakeChrome();
    const owner = makeOwner(fake);
    await owner.ensure();
    const { pid } = owner.chrome;
    await owner.stop();
    assert.equal(await untilGone(pid), true);
    assert.equal(owner.state, MAC_CHROME_STATES.stopped);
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
      const { pid } = owner.chrome;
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
    assert.equal(owner.state, MAC_CHROME_STATES.quit);
  });

  it("stops a hung launch at once on quit", async () => {
    const fake = fakeChrome({ hangGetVersion: true });
    const owner = makeOwner(fake, { launchTimeoutMs: 10000, killGraceMs: 500 });
    const waiting = owner.ensure();
    assert.ok(await until(() => fake.launches().length > 0));
    const quitStarted = Date.now();
    await owner.quit();
    assert.ok(Date.now() - quitStarted < 2500, `quit took ${Date.now() - quitStarted} ms`);
    await assert.rejects(waiting, { reason: "quitting" });
    assert.equal(await untilGone(fake.launches()[0].pid), true);
  });

  it("lets an ensure during a stop wait for it, then relaunch", async () => {
    const fake = fakeChrome();
    const owner = makeOwner(fake);
    await owner.ensure();
    const stopping = owner.stop();
    const again = owner.ensure();
    await stopping;
    await again;
    assert.equal(owner.state, MAC_CHROME_STATES.running);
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
    const pids = [first.chrome.pid, other.chrome.pid];
    await registry.quitAll();
    assert.deepEqual(await Promise.all(pids.map((pid) => untilGone(pid))), [true, true]);
    assert.deepEqual([first.state, other.state], [MAC_CHROME_STATES.quit, MAC_CHROME_STATES.quit]);
  });
});

describe("macChrome — idle stop", () => {
  it("stops after the idle period with no viewer or action", async () => {
    const owner = makeOwner(fakeChrome(), { idleStopMs: 80 });
    await owner.ensure();
    const { pid } = owner.chrome;
    assert.ok(await until(() => owner.state === MAC_CHROME_STATES.stopped));
    assert.equal(await untilGone(pid), true);
  });

  it("stays up while held or touched", async () => {
    const owner = makeOwner(fakeChrome(), { idleStopMs: 80 });
    await owner.ensure();
    const release = owner.hold();
    await sleep(200);
    assert.equal(owner.state, MAC_CHROME_STATES.running);
    release();
    release();
    for (let step = 0; step < 4; step += 1) {
      // oxlint-disable-next-line no-await-in-loop -- touches spaced across the idle period
      await sleep(40);
      owner.touch();
    }
    assert.equal(owner.state, MAC_CHROME_STATES.running);
    assert.ok(await until(() => owner.state === MAC_CHROME_STATES.stopped));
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
    const userDataDir = fs.mkdtempSync(path.join(os.tmpdir(), "mac-chrome-profile-"));
    assert.equal(signedInProfileDirectory(userDataDir), "Default");
    for (const name of ["Default", "Profile 1", "Profile 3"])
      fs.mkdirSync(path.join(userDataDir, name));
    const writeState = (profile) =>
      fs.writeFileSync(path.join(userDataDir, "Local State"), JSON.stringify({ profile }));
    writeState({ info_cache: { Default: { user_name: "a@b.com" } } });
    assert.equal(signedInProfileDirectory(userDataDir), "Default");
    writeState({
      last_used: "Profile 3",
      info_cache: { "Profile 1": { gaia_id: "1" }, "Profile 3": { user_name: "c@d.com" } },
    });
    assert.equal(signedInProfileDirectory(userDataDir), "Profile 3");
    writeState({
      last_used: "Profile 7",
      info_cache: { "Profile 1": { gaia_id: "1" }, "Profile 7": {} },
    });
    assert.equal(signedInProfileDirectory(userDataDir), "Profile 1");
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

describe("macChrome — sign-in window", () => {
  const closed = (owner) =>
    until(() => owner.state === MAC_CHROME_STATES.stopped && !owner.signingIn);

  it("relaunches headed on the start page, then headless once its last page closes", async () => {
    const fake = fakeChrome();
    const owner = makeOwner(fake, { signInGraceMs: 50 });
    await owner.ensure();
    const startUrl = "https://accounts.google.com/";
    const connection = await owner.signInHeaded(startUrl);
    const headed = fake.launches()[1].argv;
    assert.ok(!headed.includes("--headless=new"));
    assert.ok(!headed.some((arg) => arg.startsWith("--force-device-scale-factor")));
    assert.deepEqual(
      headed,
      chromeLaunchArgs({ userDataDir: owner.paths.profile, headedStartUrl: startUrl }),
    );
    assert.equal(owner.signingIn, true);

    await connection.send("Fake.closeAllPages");
    assert.ok(await closed(owner));
    await owner.ensure();
    const after = fake.launches()[2].argv;
    assert.ok(after.includes("--headless=new"));
    assert.ok(after.includes("about:blank"));
    assert.equal(owner.signingIn, false);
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
    assert.equal(owner.signingIn, false);
  });

  it("keeps the window through a managed sign-in's hand-off to a new profile's window", async () => {
    const owner = makeOwner(fakeChrome(), { signInGraceMs: 300 });
    const connection = await owner.signInHeaded("https://accounts.google.com/");
    await connection.send("Fake.closeAllPages", { reopenAfterMs: 100 });
    await sleep(600);
    assert.equal(owner.state, MAC_CHROME_STATES.running);
    assert.equal(owner.signingIn, true);
    await connection.send("Fake.closeAllPages");
    assert.ok(await closed(owner));
  });

  it("ends the sign-in and stops its Chrome when discovery fails", async () => {
    const fake = fakeChrome({ perLaunch: { 0: { failDiscover: true } } });
    const owner = makeOwner(fake);
    await assert.rejects(owner.signInHeaded("https://accounts.google.com/"), /discovery refused/);
    assert.equal(owner.signingIn, false);
    assert.equal(owner.state, MAC_CHROME_STATES.stopped);
    assert.equal(owner.holds, 0, "its hold released");
    await owner.ensure();
    assert.ok(fake.launches()[1].argv.includes("--headless=new"), "a fresh headless launch");
  });

  it("sees a window that closed before discovery, with no event to say so", async () => {
    const fake = fakeChrome({ perLaunch: { 0: { closedUnreported: true } } });
    const owner = makeOwner(fake, { signInGraceMs: 50 });
    await owner.signInHeaded("https://accounts.google.com/");
    assert.ok(await closed(owner));
    await owner.ensure();
    assert.ok(fake.launches()[1].argv.includes("--headless=new"));
  });

  it("sees a window closed before discovery answered", async () => {
    const owner = makeOwner(fakeChrome({ perLaunch: { 0: { closeBeforeDiscover: true } } }), {
      signInGraceMs: 50,
    });
    await owner.signInHeaded("https://accounts.google.com/");
    assert.ok(await closed(owner));
  });

  it("refuses everyone but the sign-in itself while the window is up", async () => {
    const fake = fakeChrome();
    const owner = makeOwner(fake, { signInGraceMs: 50 });
    const signingIn = owner.signInHeaded("https://accounts.google.com/");
    await sleep(0);
    await assert.rejects(owner.ensure(), { reason: "signing_in" });
    const connection = await signingIn;
    await assert.rejects(owner.ensure(), { reason: "signing_in" });
    await connection.send("Fake.closeAllPages");
    assert.ok(await closed(owner));
    const headless = await owner.ensure();
    assert.notEqual(headless, connection);
    assert.equal(fake.launches().length, 2);
  });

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
    assert.equal(owner.signingIn, true);
    assert.equal(fake.launches().length, 2, "only the sign-in window launched");
    await connection.send("Fake.closeAllPages");
    assert.ok(await closed(owner));
  });

  it("holds Chrome for the window's lifetime, so the idle stop doesn't close it", async () => {
    const owner = makeOwner(fakeChrome(), { idleStopMs: 80, signInGraceMs: 50 });
    const connection = await owner.signInHeaded("https://accounts.google.com/");
    await sleep(300);
    assert.equal(owner.state, MAC_CHROME_STATES.running);
    await connection.send("Fake.closeAllPages");
    assert.ok(await closed(owner));
  });

  it("ends the sign-in when its window crashes, so the next use is headless", async () => {
    const fake = fakeChrome({ perLaunch: { 0: { crashAfterMs: 80 } } });
    const owner = makeOwner(fake, { stableRunMs: 0 });
    await owner.signInHeaded("https://accounts.google.com/");
    assert.ok(await closed(owner));
    await owner.ensure();
    assert.ok(fake.launches()[1].argv.includes("--headless=new"));
  });
});

describe("macChrome — reset", () => {
  it("stops Chrome and deletes the shared profile and its logs", async () => {
    const fake = fakeChrome();
    const owner = makeOwner(fake);
    await owner.ensure();
    const { pid } = owner.chrome;
    fs.writeFileSync(path.join(owner.paths.profile, "Default", "Cookies"), "secret");
    fs.writeFileSync(`${owner.paths.log}.1`, "launch failed at https://private.example/");
    await owner.reset();
    assert.equal(await untilGone(pid), true);
    assert.equal(fs.existsSync(owner.paths.profile), false);
    assert.equal(fs.existsSync(owner.paths.log), false);
    assert.equal(fs.existsSync(`${owner.paths.log}.1`), false);
    await owner.ensure();
    assert.equal(fs.existsSync(path.join(owner.paths.profile, "Default", "Cookies")), false);
  });

  it("refuses a profile reached through a symlink, deleting nothing", async () => {
    const owner = makeOwner(fakeChrome());
    const elsewhere = fs.mkdtempSync(path.join(os.tmpdir(), "mac-chrome-reset-"));
    fs.writeFileSync(path.join(elsewhere, "keep"), "x");
    fs.mkdirSync(owner.paths.root, { recursive: true });
    fs.symlinkSync(elsewhere, owner.paths.profile);
    await assert.rejects(owner.reset(), { reason: "unsafe_path" });
    assert.equal(fs.readFileSync(path.join(elsewhere, "keep"), "utf8"), "x");
  });

  it("starts an ensure() queued behind a reset only after the profile is gone", async () => {
    const fake = fakeChrome({ ignoreBrowserClose: true });
    // Chrome ignoring Browser.close makes the reset's stop slow.
    const owner = makeOwner(fake, { stopGraceMs: 300 });
    await owner.ensure();
    fs.writeFileSync(path.join(owner.paths.profile, "Cookies"), "old sign-in");
    const resetting = owner.reset();
    const queued = owner.ensure();
    await resetting;
    await queued;
    const relaunch = fake.launches()[1];
    assert.ok(relaunch, "relaunched after the reset");
    assert.equal(relaunch.profileEntries.includes("Cookies"), false, "launched on the old profile");
  });
});
