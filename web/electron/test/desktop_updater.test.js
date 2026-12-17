// Direct unit tests for the desktop auto-updater module.
//
// Unlike update-main.test.js (which boots the whole main.js in a vm to prove
// the wiring is hooked up), this file requires the module normally and drives
// its API with in-memory fakes for every injected dependency. That keeps the
// updater's own behavior — config normalization, feed gating, consent, event
// broadcasts, manual-error surfacing, and the install handoff — tested at the
// unit boundary the refactor introduced.

const { describe, it } = require("node:test");
const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");
const fs = require("node:fs");
const path = require("node:path");
const yaml = require("js-yaml");

const {
  createDesktopUpdater,
  describeUpdateError,
  normalizeUpdateConfig,
  isUpdateSecurityError,
  UPDATE_MODES,
  UPDATES_UNAVAILABLE_IN_DEV,
} = require("../src/desktop_updater");

// electron-updater's own HTTP error type, resolved the way electron-updater loads it.
const { createHttpError } = require(
  require.resolve("builder-util-runtime", {
    paths: [path.dirname(require.resolve("electron-updater/package.json"))],
  }),
);

const PINNED_ORIGIN = "https://server.example";
const CHALLENGE_PAGE =
  "<!DOCTYPE html><html><head><title>Security Checkpoint</title>" +
  '<script src="/challenge.js" integrity="sha512-c2lnbmF0dXJl"></script></head><body>' +
  "<noscript>Enable JavaScript to continue</noscript><script>solveChallenge()</script></body></html>";

/** The error electron-updater raises when the feed answers with an HTML error page. */
function feedHttpError(statusCode, body = CHALLENGE_PAGE) {
  return createHttpError(
    { statusCode, statusMessage: "", headers: { "content-type": "text/html; charset=utf-8" } },
    `method: GET url: https://updates.example/latest-mac.yml?noCache=1\n\nData:\n${body}\n`,
  );
}

/**
 * Build a fully-faked updater plus handles for asserting on the injected deps.
 *
 * @param {object} [opts]
 * @param {Record<string, unknown>} [opts.settings] Initial persisted settings.
 * @param {boolean} [opts.isPackaged] Simulate a packaged build.
 * @param {boolean} [opts.forceDevUpdateConfig] Enable the development update config.
 * @param {boolean} [opts.updatesEnabled] Whether this build may use the update feed.
 * @param {boolean} [opts.pinnedSender] Whether IPC calls count as trusted.
 * @param {Array<{response: number}>} [opts.dialogResponses] Queued dialog answers.
 * @param {() => string} [opts.getCurrentVersion] Display-version override.
 */
function makeUpdater({
  settings = {},
  isPackaged = false,
  forceDevUpdateConfig = false,
  updatesEnabled = true,
  pinnedSender = true,
  dialogResponses = [{ response: 1 }],
  getCurrentVersion,
} = {}) {
  let store = { ...settings };
  const calls = {
    sent: [],
    showMessageBox: [],
    appQuit: 0,
    downloadUpdate: 0,
    quitAndInstall: [],
    intervals: [],
    clearedIntervals: 0,
  };

  const win = {
    isDestroyed: () => false,
    webContents: {
      send: (channel, payload) => calls.sent.push({ channel, payload }),
    },
  };

  const autoUpdater = new EventEmitter();
  autoUpdater.autoDownload = true;
  autoUpdater.autoInstallOnAppQuit = true;
  autoUpdater.forceDevUpdateConfig = forceDevUpdateConfig;
  autoUpdater.checkForUpdates = () => {
    calls.checkForUpdates = (calls.checkForUpdates ?? 0) + 1;
    return Promise.resolve();
  };
  autoUpdater.downloadUpdate = () => {
    calls.downloadUpdate += 1;
    return Promise.resolve();
  };
  autoUpdater.quitAndInstall = (...args) => calls.quitAndInstall.push(args);

  const ipcHandlers = new Map();

  const deps = {
    app: {
      isPackaged,
      getVersion: () => "0.3.0",
      quit: () => {
        calls.appQuit += 1;
      },
    },
    BrowserWindow: {
      getAllWindows: () => [win],
      fromWebContents: () => win,
    },
    ipcMain: {
      handle: (channel, handler) => ipcHandlers.set(channel, handler),
    },
    dialog: {
      showMessageBox: (dialogWin, options) => {
        calls.showMessageBox.push({ win: dialogWin, options });
        return Promise.resolve(dialogResponses.shift() ?? { response: 1 });
      },
    },
    nativeImage: {
      createFromPath: () => ({ isEmpty: () => true }),
    },
    autoUpdater,
    loadSettings: () => ({ ...store }),
    saveSettings: (next) => {
      store = { ...next };
    },
    isPinnedOriginSender: () => pinnedSender,
    pinnedOrigin: () => PINNED_ORIGIN,
    iconPath: "/icons/icon.png",
    forceDevUpdateConfig,
    updatesEnabled,
    getCurrentVersion,
  };

  const updater = createDesktopUpdater(deps);
  return {
    updater,
    autoUpdater,
    calls,
    ipcHandlers,
    win,
    event: { sender: {} },
    readSettings: () => ({ ...store }),
  };
}

function plain(value) {
  return JSON.parse(JSON.stringify(value));
}

describe("desktop_updater — pure helpers", () => {
  it("normalizes unknown/missing config to safe defaults", () => {
    assert.deepEqual(normalizeUpdateConfig({}), {
      mode: "default",
      autoInstall: true,
      skippedVersion: null,
    });
    assert.deepEqual(normalizeUpdateConfig({ update_mode: "bogus" }).mode, "default");
    assert.deepEqual(
      normalizeUpdateConfig({
        update_mode: "manual",
        update_auto_install: false,
        update_skipped_version: "0.4.0",
      }),
      { mode: "manual", autoInstall: false, skippedVersion: "0.4.0" },
    );
  });

  it("exposes the update-mode set and dev-unavailable message", () => {
    assert.deepEqual([...UPDATE_MODES].sort(), ["default", "manual", "none", "start"]);
    assert.match(UPDATES_UNAVAILABLE_IN_DEV, /unavailable in development/);
  });

  it("uses the production update endpoint in development", () => {
    const devConfig = yaml.load(
      fs.readFileSync(path.join(__dirname, "../dev-app-update.yml"), "utf8"),
    );
    const packageConfig = require("../package.json");

    assert.equal(devConfig.url, packageConfig.build.publish[0].url);
    assert.match(devConfig.url, /^https:\/\//);
  });

  it("classifies signing/integrity errors as security errors", () => {
    assert.equal(isUpdateSecurityError("sha512 mismatch"), true);
    assert.equal(isUpdateSecurityError("app is not signed"), true);
    assert.equal(isUpdateSecurityError("Cannot find latest.yml: 404"), false);
  });

  it("describes updater errors in one short line", () => {
    assert.equal(
      describeUpdateError(feedHttpError(429)),
      "The update server returned HTTP 429 (Too Many Requests). Try again later.",
    );
    assert.equal(
      describeUpdateError(feedHttpError(503)),
      "The update server returned HTTP 503 (Service Unavailable). Try again later.",
    );
    assert.equal(
      describeUpdateError(feedHttpError(403)),
      "The update server returned HTTP 403 (Forbidden).",
    );
    assert.equal(
      describeUpdateError(new Error("Cannot find latest.yml: 404\n    at Provider.request")),
      "Cannot find latest.yml: 404",
    );
    const longLine = describeUpdateError(new Error(`Cannot parse update info: ${"x".repeat(500)}`));
    assert.equal(longLine.length, 300);
    assert.ok(longLine.endsWith("…"));
  });
});

describe("desktop_updater — config persistence", () => {
  it("preserves unrelated settings keys when writing update config", () => {
    const h = makeUpdater({
      settings: {
        server_url: "https://server.example/app",
        window_bounds: { width: 1200, height: 800 },
        update_mode: "start",
      },
    });

    assert.deepEqual(
      plain(
        h.updater.setConfig({
          mode: "manual",
          autoInstall: false,
          skippedVersion: "0.4.0",
          ignored: "value",
        }),
      ),
      { mode: "manual", autoInstall: false, skippedVersion: "0.4.0" },
    );

    const saved = h.readSettings();
    assert.equal(saved.server_url, "https://server.example/app");
    assert.deepEqual(saved.window_bounds, { width: 1200, height: 800 });
    assert.equal(saved.update_mode, "manual");
    assert.equal(saved.update_auto_install, false);
    assert.equal(saved.update_skipped_version, "0.4.0");
    assert.equal(saved.mode, undefined);

    h.updater.setConfig({ mode: "bogus" });
    assert.equal(h.readSettings().update_mode, "manual");
  });
});

describe("desktop_updater — event wiring + broadcast", () => {
  it("broadcasts updater events and replays the latest status", () => {
    const h = makeUpdater({ forceDevUpdateConfig: true, settings: { update_mode: "manual" } });
    h.updater.init();

    h.autoUpdater.emit("update-available", { version: "0.4.0" });

    assert.equal(h.autoUpdater.forceDevUpdateConfig, true);
    assert.deepEqual(plain(h.updater.getStatus()), {
      state: "available",
      currentVersion: "0.3.0",
      info: { version: "0.4.0" },
    });
    assert.deepEqual(plain(h.calls.sent), [
      {
        channel: "omnigent:update-status",
        payload: {
          state: "available",
          currentVersion: "0.3.0",
          info: { version: "0.4.0" },
        },
      },
    ]);

    h.autoUpdater.emit("update-downloaded", { version: "0.4.0" });
    assert.deepEqual(plain(h.updater.getStatus()), {
      state: "downloaded",
      currentVersion: "0.3.0",
      info: { version: "0.4.0" },
    });
  });

  it("uses an injected display version for update prompts", () => {
    const h = makeUpdater({
      forceDevUpdateConfig: true,
      settings: { update_mode: "manual" },
      getCurrentVersion: () => "0.2.0",
    });
    h.updater.init();

    h.autoUpdater.emit("update-available", { version: "0.4.0" });
    assert.equal(h.updater.getStatus().currentVersion, "0.2.0");

    h.autoUpdater.emit("update-downloaded", { version: "0.4.0" });
    assert.equal(h.updater.getStatus().currentVersion, "0.2.0");
  });

  it("start mode kicks off a check with no lingering periodic timer", () => {
    // "start" runs one check at launch (unlike "default", which also schedules
    // a 6-hour re-check); asserting on it avoids leaving a live interval that
    // would keep the test process alive.
    const h = makeUpdater({ isPackaged: true, settings: { update_mode: "start" } });
    h.updater.init();
    assert.equal(h.calls.checkForUpdates, 1);
  });
});

describe("desktop_updater — check errors", () => {
  it("restores the prior state after a background check fails", async () => {
    const h = makeUpdater({ forceDevUpdateConfig: true, settings: { update_mode: "start" } });
    h.autoUpdater.checkForUpdates = () => {
      const err = new Error("background feed unavailable");
      h.autoUpdater.emit("checking-for-update");
      h.autoUpdater.emit("error", err);
      return Promise.reject(err);
    };

    h.updater.init();
    await Promise.resolve();

    assert.deepEqual(plain(h.updater.getStatus()), { state: "idle" });
  });

  it("surfaces manual check failures without a false available/none flip", async () => {
    const h = makeUpdater({ forceDevUpdateConfig: true, settings: { update_mode: "manual" } });
    h.updater.init();
    h.autoUpdater.checkForUpdates = () => {
      const err = new Error("Cannot find latest.yml: 404");
      h.autoUpdater.emit("error", err);
      return Promise.reject(err);
    };

    await assert.rejects(h.updater.checkForUpdates({ manual: true }), /latest\.yml/);
    assert.deepEqual(plain(h.updater.getStatus()), {
      state: "idle",
      lastError: "Cannot find latest.yml: 404",
    });
  });

  it("marks signing errors as error-security", async () => {
    const h = makeUpdater({ forceDevUpdateConfig: true, settings: { update_mode: "manual" } });
    h.updater.init();
    h.autoUpdater.checkForUpdates = () => {
      const err = new Error("sha512 checksum mismatch");
      h.autoUpdater.emit("error", err);
      return Promise.reject(err);
    };

    await assert.rejects(h.updater.checkForUpdates({ manual: true }), /sha512/);
    assert.equal(h.updater.getStatus().state, "error-security");
  });

  it("reports a blocked feed request by its HTTP status instead of the response page", async () => {
    const h = makeUpdater({ forceDevUpdateConfig: true, settings: { update_mode: "manual" } });
    h.updater.init();
    const err = feedHttpError(429);
    h.autoUpdater.checkForUpdates = () => {
      h.autoUpdater.emit("error", err);
      return Promise.reject(err);
    };
    const expected = "The update server returned HTTP 429 (Too Many Requests). Try again later.";

    await assert.rejects(h.updater.checkForUpdates({ manual: true }), (rejection) => {
      assert.equal(rejection.message, expected);
      assert.equal(rejection.cause, err);
      return true;
    });
    assert.deepEqual(plain(h.updater.getStatus()), { state: "idle", lastError: expected });

    h.autoUpdater.emit("checking-for-update");
    h.autoUpdater.checkForUpdates = () => Promise.reject(err);
    await assert.rejects(h.updater.checkForUpdates({ manual: true }), { message: expected });
    assert.deepEqual(plain(h.updater.getStatus()), { state: "idle", lastError: expected });
  });
});

describe("desktop_updater — downloads", () => {
  it("preserves a downloaded update instead of re-checking", async () => {
    const h = makeUpdater({ forceDevUpdateConfig: true, settings: { update_mode: "manual" } });
    h.updater.init();
    h.autoUpdater.emit("update-downloaded", { version: "0.4.0" });

    await h.updater.checkForUpdates({ manual: true });
    h.autoUpdater.emit("checking-for-update");
    h.autoUpdater.emit("update-not-available");

    assert.equal(h.calls.checkForUpdates ?? 0, 0);
    assert.deepEqual(plain(h.updater.getStatus()), {
      state: "downloaded",
      currentVersion: "0.3.0",
      info: { version: "0.4.0" },
    });
  });

  it("broadcasts a cached 0% state as soon as downloading starts", async () => {
    const h = makeUpdater({ forceDevUpdateConfig: true, settings: { update_mode: "manual" } });
    h.updater.init();
    let finishDownload;
    h.autoUpdater.downloadUpdate = () =>
      new Promise((resolve) => {
        finishDownload = resolve;
      });

    const download = h.updater.downloadUpdate();
    assert.deepEqual(plain(h.updater.getStatus()), {
      state: "downloading",
      progress: { percent: 0 },
    });

    finishDownload();
    await download;
  });

  it("leaves downloading state and exposes a retryable error", async () => {
    const h = makeUpdater({ forceDevUpdateConfig: true, settings: { update_mode: "manual" } });
    h.updater.init();
    h.autoUpdater.emit("download-progress", { percent: 42 });
    h.autoUpdater.downloadUpdate = () => Promise.reject(new Error("download interrupted"));

    await assert.rejects(h.updater.downloadUpdate(), /download interrupted/);
    assert.deepEqual(plain(h.updater.getStatus()), {
      state: "idle",
      lastError: "download interrupted",
    });

    const err = feedHttpError(503);
    h.autoUpdater.downloadUpdate = () => Promise.reject(err);
    const expected = "The update server returned HTTP 503 (Service Unavailable). Try again later.";
    await assert.rejects(h.updater.downloadUpdate(), (rejection) => {
      assert.equal(rejection.message, expected);
      assert.equal(rejection.cause, err);
      return true;
    });
    assert.deepEqual(plain(h.updater.getStatus()), { state: "idle", lastError: expected });
  });
});

describe("desktop_updater — development update config gating", () => {
  it("does not offer production updates to a packaged dev build", async () => {
    const h = makeUpdater({ isPackaged: true, updatesEnabled: false });
    h.updater.init();
    assert.equal(h.calls.checkForUpdates ?? 0, 0);
    await assert.rejects(h.updater.checkForUpdates({ manual: true }), /unavailable in development/);
  });

  it("blocks manual paths when the feed is unavailable in development", async () => {
    const h = makeUpdater({ settings: { update_mode: "manual" } });
    h.updater.registerIpc();

    await Promise.all(
      [
        "omnigent:update-check",
        "omnigent:update-download",
        "omnigent:update-install",
        "omnigent:set-update-config",
      ].map((channel) =>
        assert.rejects(
          h.ipcHandlers.get(channel)(h.event, { mode: "manual" }),
          /unavailable in development/,
        ),
      ),
    );
    assert.equal(h.calls.showMessageBox.length, 0);
    assert.equal(h.calls.checkForUpdates ?? 0, 0);
    assert.equal(h.calls.downloadUpdate, 0);
    assert.equal(h.updater.installPending, false);
  });
});

describe("desktop_updater — IPC trust + consent", () => {
  it("rejects every privileged handler from a non-pinned sender", async () => {
    const h = makeUpdater({ pinnedSender: false });
    h.updater.registerIpc();

    const cases = [
      ["omnigent:get-update-config", []],
      ["omnigent:get-update-status", []],
      ["omnigent:update-check", []],
      ["omnigent:update-download", []],
      ["omnigent:update-install", []],
      ["omnigent:set-update-config", [{ mode: "manual" }]],
    ];
    await Promise.all(
      cases.map(([channel, args]) =>
        assert.rejects(
          Promise.resolve().then(() => h.ipcHandlers.get(channel)(h.event, ...args)),
          /connected server page/,
        ),
      ),
    );
  });

  it("prompts and runs each privileged action when approved", async () => {
    // download
    let h = makeUpdater({ forceDevUpdateConfig: true, settings: { update_mode: "manual" } });
    h.updater.init();
    h.updater.registerIpc();
    await h.ipcHandlers.get("omnigent:update-download")(h.event);
    assert.equal(h.calls.showMessageBox.length, 1);
    assert.equal(h.calls.showMessageBox[0].options.message, "Download an Omnigent update?");
    assert.equal(h.calls.downloadUpdate, 1);

    // set-config
    h = makeUpdater({ forceDevUpdateConfig: true, settings: { update_mode: "start" } });
    h.updater.init();
    h.updater.registerIpc();
    await h.ipcHandlers.get("omnigent:set-update-config")(h.event, { mode: "manual" });
    assert.equal(h.calls.showMessageBox[0].options.message, "Change Omnigent update settings?");
    assert.equal(h.readSettings().update_mode, "manual");
  });

  it("does not let a denied consent run the action", async () => {
    const h = makeUpdater({
      forceDevUpdateConfig: true,
      settings: { update_mode: "start" },
      dialogResponses: [{ response: 0 }],
    });
    h.updater.init();
    h.updater.registerIpc();

    await assert.rejects(h.ipcHandlers.get("omnigent:update-download")(h.event), /approved/);
    assert.equal(h.calls.downloadUpdate, 0);
  });
});

describe("desktop_updater — install handoff", () => {
  it("routes an approved install through before-quit to quitAndInstall", async () => {
    const h = makeUpdater({ forceDevUpdateConfig: true, settings: { update_mode: "manual" } });
    h.updater.init();
    h.autoUpdater.emit("update-downloaded", { version: "0.4.0" });
    h.updater.registerIpc();

    await h.ipcHandlers.get("omnigent:update-install")(h.event);
    assert.equal(h.calls.showMessageBox.length, 1);
    assert.equal(h.updater.installPending, true);
    assert.equal(h.calls.appQuit, 1);

    assert.equal(h.updater.quitAndInstallIfPending(), true);
    assert.deepEqual(h.calls.quitAndInstall, [[false, true]]);
  });

  it("install fails cleanly when no update is downloaded", async () => {
    const h = makeUpdater({ forceDevUpdateConfig: true, settings: { update_mode: "manual" } });
    h.updater.init();
    h.updater.registerIpc();

    await assert.rejects(
      h.ipcHandlers.get("omnigent:update-install")(h.event),
      /No downloaded update/,
    );
    assert.equal(h.updater.installPending, false);
    assert.equal(h.calls.appQuit, 0);
    // Nothing pending → the before-quit handoff is a no-op.
    assert.equal(h.updater.quitAndInstallIfPending(), false);
    assert.deepEqual(h.calls.quitAndInstall, []);
  });
});
