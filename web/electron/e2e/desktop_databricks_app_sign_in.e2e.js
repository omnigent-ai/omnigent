// Desktop e2e: connect to an Omnigent server hosted as a Databricks App whose
// company IdP rejects embedded browsers (fixtures/fakeDatabricksApp.js).

"use strict";

const { describe, it, before, after } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const {
  desktopDepsAvailable,
  spawnServer,
  launchDesktop,
  saveRecording,
} = require("./desktopHarness");
const {
  databricksAppNetworkEnv,
  opensslAvailable,
  startFakeDatabricksApp,
} = require("./fixtures/fakeDatabricksApp");

const deps = desktopDepsAvailable();
const skip = !deps.ok
  ? `missing deps: ${deps.missing.join(", ")}`
  : !opensslAvailable() && "missing openssl";
const RECORD_DIR = path.join(__dirname, "recordings", "desktop-databricks-app-sign-in");
const PRELOADS = ["databricksAppNetwork.cjs", "fakeSystemBrowser.cjs"].map((file) =>
  path.join(__dirname, "fixtures", file),
);
const SIGNED_IN_TEXT = "desktop-user@example.test";
const REJECTED_TEXT = "Your device doesn't meet the security requirements";

describe("desktop shell — Databricks App behind a device-trust IdP", { skip }, () => {
  let tmpDir;
  let server;
  let standin;

  before(async () => {
    tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "omni-desktop-dbapp-"));
    server = await spawnServer(tmpDir, { env: () => ({ OMNIGENT_AUTH_PROVIDER: "header" }) });
    standin = await startFakeDatabricksApp({ upstream: server.serverUrl, dir: tmpDir });
  });

  after(async () => {
    if (standin) await standin.close();
    if (server) await server.close();
    if (tmpDir) fs.rmSync(tmpDir, { recursive: true, force: true });
  });

  it("signs in outside the app window on connect and after a relaunch", async () => {
    const home = path.join(tmpDir, "home");
    fs.mkdirSync(home, { recursive: true });
    const userDataDir = path.join(tmpDir, "user-data");
    const launch = () =>
      launchDesktop({
        recordDir: RECORD_DIR,
        userDataDir,
        env: { HOME: home, ...databricksAppNetworkEnv(standin) },
        preload: PRELOADS,
      });
    const settle = (window) =>
      window
        .getByText(SIGNED_IN_TEXT, { exact: true })
        .or(window.getByText(REJECTED_TEXT))
        .waitFor({ state: "visible", timeout: 30_000 });
    const assertOmnigentWithoutIdp = async (window, windowUrls) => {
      assert.ok(
        windowUrls.every((url) => !url.startsWith(standin.idpOrigin)),
        `the app window loaded the company IdP: ${JSON.stringify(windowUrls)}`,
      );
      assert.ok(
        await window.getByText(SIGNED_IN_TEXT, { exact: true }).isVisible(),
        "Omnigent did not open",
      );
    };

    let desktop = await launch();
    const connectUrls = [];
    try {
      desktop.window.on("framenavigated", (frame) => {
        if (frame === desktop.window.mainFrame()) connectUrls.push(frame.url());
      });
      const urlField = desktop.window.locator("#url");
      await urlField.waitFor({ state: "visible", timeout: 15_000 });
      await urlField.fill(standin.appUrl);
      await desktop.window.locator("#connect").click();
      await settle(desktop.window);
      await assertOmnigentWithoutIdp(desktop.window, connectUrls);
    } finally {
      await desktop.electronApp.close();
      await desktop.stopDisplayCapture();
      saveRecording(RECORD_DIR, "databricks-app-connect");
    }

    desktop = await launch();
    const relaunchUrls = [desktop.window.url()];
    try {
      desktop.window.on("framenavigated", (frame) => {
        if (frame === desktop.window.mainFrame()) relaunchUrls.push(frame.url());
      });
      await settle(desktop.window);
      await assertOmnigentWithoutIdp(desktop.window, relaunchUrls);
    } finally {
      await desktop.electronApp.close();
      await desktop.stopDisplayCapture();
      saveRecording(RECORD_DIR, "databricks-app-relaunch");
    }
  });
});
