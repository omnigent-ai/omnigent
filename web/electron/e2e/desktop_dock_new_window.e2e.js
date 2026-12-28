// The Dock menu's New Window opens a window on the same page, or on the saved server when none is open.
// Run: OMNIGENT_PW_NO_SANDBOX=1 xvfb-run -a node --test e2e/desktop_dock_new_window.e2e.js
// Env: OMNIGENT_PYTHON (backend), OMNIGENT_DESKTOP_RECORD_DIR (paced recording).

"use strict";

const { it } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { desktopDepsAvailable, launchDesktop, saveRecording } = require("./desktopHarness");
const { eventually, jsonRequest, startDesignBackend } = require("./desktopDesignPromptHarness");

const RECORD_DIR = process.env.OMNIGENT_DESKTOP_RECORD_DIR;
const SESSION_TITLE = "Rollout plan";

const deps = desktopDepsAvailable();

let recordingStart = Date.now();
function step(label) {
  if (RECORD_DIR)
    console.log(`step ${((Date.now() - recordingStart) / 1000).toFixed(1)}s ${label}`);
}

function pause(ms = 1_500) {
  return new Promise((resolve) => {
    setTimeout(resolve, RECORD_DIR ? ms : 0);
  });
}

function jsonBody(method, body) {
  return { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
}

/** Required before main.js: records the Dock menu main.js installs, via a stand-in Dock off macOS. */
function writeDockCapture(tmpDir) {
  const file = path.join(tmpDir, "capture-dock-menu.cjs");
  fs.writeFileSync(
    file,
    `const { app } = require("electron");\n` +
      `const capture = (menu) => { global.omnigentTestDockMenu = menu; };\n` +
      `if (app.dock) {\n` +
      `  const setMenu = app.dock.setMenu.bind(app.dock);\n` +
      `  app.dock.setMenu = (menu) => { capture(menu); setMenu(menu); };\n` +
      `} else {\n` +
      `  Object.defineProperty(app, "dock", { configurable: true, value: { setMenu: capture } });\n` +
      `}\n`,
  );
  return file;
}

/** Each app window showing the server, read in the main process. */
function listWindows(electronApp) {
  return electronApp.evaluate(({ BrowserWindow }) =>
    BrowserWindow.getAllWindows()
      .filter((win) => !win.isDestroyed() && /^https?:/.test(win.webContents.getURL()))
      .map((win) => ({ id: win.id, url: win.webContents.getURL() })),
  );
}

/** Click the Dock menu's New Window, as the user does from the right-click menu. */
async function clickDockNewWindow(electronApp) {
  const label = await electronApp.evaluate(() => {
    const item = global.omnigentTestDockMenu?.getMenuItemById("dock_new_window");
    if (!item) return null;
    item.click();
    return item.label;
  });
  assert.equal(label, "New Window", "the Dock menu has a New Window item");
}

async function seededBackend(tmpDir) {
  const backend = await startDesignBackend(tmpDir);
  await jsonRequest(
    `${backend.serverUrl}/v1/sessions/${backend.sessionId}`,
    jsonBody("PATCH", { title: SESSION_TITLE }),
  );
  return backend;
}

/** Launch the shell on the seeded session, run `journey`, and keep its recording. */
async function withDesktop(name, journey) {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), `omnigent-${name}-`));
  const recordDir = RECORD_DIR || path.join(tmpDir, "recordings");
  let backend;
  let app;
  try {
    backend = await seededBackend(tmpDir);
    recordingStart = Date.now();
    app = await launchDesktop({
      serverUrl: backend.serverUrl,
      recordDir,
      userDataDir: path.join(tmpDir, "profile"),
      preload: [writeDockCapture(tmpDir)],
      // The display capture films every window; per-page clips would each show only one.
      pageVideo: false,
    });
    await journey({ ...backend, ...app });
    // End the clip on the journey's outcome rather than on the windows closing.
    await app.stopDisplayCapture();
  } finally {
    if (app) {
      await app.electronApp.close().catch(() => {});
      await app.stopDisplayCapture();
      const saved = saveRecording(recordDir, name);
      if (RECORD_DIR && saved.length === 0) {
        console.warn(`Desktop ${name}: the display capture recorded nothing`);
      } else if (RECORD_DIR) {
        console.log(`Desktop ${name} recordings: ${saved.join(", ")}`);
      }
    }
    await backend?.close();
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
}

const options = {
  skip: deps.ok ? false : `missing deps: ${deps.missing.join(", ")}`,
  timeout: 240_000,
};

/** Focus window `id` in the main process, as clicking it does. */
async function focusWindow(electronApp, id) {
  await electronApp.evaluate(({ BrowserWindow }, windowId) => {
    BrowserWindow.fromId(windowId).focus();
  }, id);
}

/** A small non-Omnigent window in front, standing in for another app having focus. */
async function focusAnotherApp(electronApp) {
  await electronApp.evaluate(({ BrowserWindow }) => {
    const other = new BrowserWindow({ width: 420, height: 160, x: 40, y: 40 });
    void other.loadURL(
      "data:text/html,<body style='font:24px sans-serif;padding:24px'>Another app in front</body>",
    );
    other.focus();
  });
  await eventually(
    () =>
      electronApp.evaluate(
        ({ BrowserWindow }) =>
          !/^https?:/.test(BrowserWindow.getFocusedWindow()?.webContents.getURL() ?? "http:"),
      ),
    "another app focused",
    10_000,
  );
}

it(
  "opens a new window on the most recently used window's page from the Dock menu",
  options,
  async () => {
    await withDesktop("demo-cuj-1", async ({ electronApp, window, serverUrl, sessionId }) => {
      await window.goto(`${serverUrl}/c/${sessionId}`);
      await window.getByText(SESSION_TITLE).first().waitFor({ timeout: 45_000 });
      step("session open in the only window");
      await pause();
      const [first] = await listWindows(electronApp);

      await clickDockNewWindow(electronApp);
      step("Dock menu New Window clicked");
      const second = await eventually(
        () => electronApp.windows().find((page) => page !== window && page.url().includes("/c/")),
        "new window",
        20_000,
      );
      await second.getByText(SESSION_TITLE).first().waitFor({ timeout: 45_000 });
      step("new window shows the same session");
      assert.equal(new URL(second.url()).pathname, `/c/${sessionId}`);
      const afterFirst = await listWindows(electronApp);
      assert.equal(afterFirst.length, 2);
      await pause(2_500);

      // The newer window moves to the home page and is used last; then another app takes focus.
      await second.goto(`${serverUrl}/`);
      await eventually(() => new URL(second.url()).pathname === "/", "home page");
      await focusWindow(electronApp, afterFirst.find((win) => win.id !== first.id).id);
      step("newer window on the home page, used last");
      await pause();
      await focusAnotherApp(electronApp);
      step("another app in front");
      await pause();

      await clickDockNewWindow(electronApp);
      step("Dock menu New Window clicked again");
      const third = await eventually(
        () =>
          electronApp
            .windows()
            .find((page) => page !== window && page !== second && /^https?:/.test(page.url())),
        "third window",
        20_000,
      );
      await third.waitForLoadState("domcontentloaded");
      // Cloning the oldest window instead would reopen the session.
      assert.equal(new URL(third.url()).pathname, "/");
      assert.equal((await listWindows(electronApp)).length, 3);
      step("third window clones the home page of the window used last");
      await pause(2_500);

      // Now the oldest window, still on the session, is used last.
      await focusWindow(electronApp, first.id);
      step("oldest window, on the session, used last");
      await pause();
      await focusAnotherApp(electronApp);
      step("another app in front");
      await pause();

      await clickDockNewWindow(electronApp);
      step("Dock menu New Window clicked a third time");
      const known = [window, second, third];
      const fourth = await eventually(
        () =>
          electronApp
            .windows()
            .find((page) => !known.includes(page) && /^https?:/.test(page.url())),
        "fourth window",
        20_000,
      );
      await fourth.getByText(SESSION_TITLE).first().waitFor({ timeout: 45_000 });
      // Cloning the newest window instead would open the home page.
      assert.equal(new URL(fourth.url()).pathname, `/c/${sessionId}`);
      assert.equal((await listWindows(electronApp)).length, 4);
      step("fourth window clones the session of the window used last");
      await pause(3_000);
    });
  },
);

it("opens a window on the saved server from the Dock menu when none is open", options, async () => {
  await withDesktop("demo-cuj-2", async ({ electronApp, window, serverUrl, sessionId }) => {
    await window.goto(`${serverUrl}/c/${sessionId}`);
    await window.getByText(SESSION_TITLE).first().waitFor({ timeout: 45_000 });
    step("session open in the only window");
    await pause();
    // macOS keeps the app running after its last window closes; Linux and Windows quit, so a
    // hidden window stands in for that.
    await electronApp.evaluate(({ BrowserWindow }) => {
      global.omnigentTestKeepAlive = new BrowserWindow({ show: false });
    });
    await electronApp.evaluate(({ BrowserWindow }) => {
      for (const win of BrowserWindow.getAllWindows()) {
        if (win !== global.omnigentTestKeepAlive) win.close();
      }
    });
    await eventually(async () => (await listWindows(electronApp)).length === 0, "window closed");
    step("last window closed; the app keeps running");
    await pause(2_500);

    await clickDockNewWindow(electronApp);
    step("Dock menu New Window clicked");
    const opened = await eventually(
      () =>
        electronApp
          .windows()
          .find((page) => page !== window && !page.isClosed() && page.url().startsWith(serverUrl)),
      "new window",
      20_000,
    );
    await opened
      .getByRole("button", { name: "Open sidebar" })
      .or(opened.locator("textarea"))
      .first()
      .waitFor({ timeout: 45_000 });
    step("new window opens on the saved server");
    assert.equal(new URL(opened.url()).origin, serverUrl);
    assert.notEqual(new URL(opened.url()).pathname, `/c/${sessionId}`);
    assert.equal((await listWindows(electronApp)).length, 1);
    await pause(3_000);
  });
});
