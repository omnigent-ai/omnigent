"use strict";

const fs = require("node:fs");
const path = require("node:path");
const { desktopBrowserWindow, launchDesktop } = require("./desktopHarness");

const THIS_MACHINE_HOST_ID = "a".repeat(32);

// Launch with a live daemon enrolled for this machine; only `backend.sessionId`
// reports this host ID, every other session reports a remote host.
async function launchThisMachineDesktop({ backend, scratch, recordDir, preload = [] }) {
  const machineHome = path.join(scratch, "machine");
  const stateDir = path.join(machineHome, ".omnigent");
  fs.mkdirSync(path.join(stateDir, "daemons"), { recursive: true });
  fs.writeFileSync(
    path.join(stateDir, "config.yaml"),
    `host:\n  host_id: ${THIS_MACHINE_HOST_ID}\n`,
  );
  // Disk-backed enrollment and a live PID exercise the production predicate.
  fs.writeFileSync(
    path.join(stateDir, "daemons", "local.json"),
    JSON.stringify({
      pid: process.pid,
      target: backend.serverUrl,
      server_url: backend.serverUrl,
      mode: "server",
      host_id: THIS_MACHINE_HOST_ID,
    }),
  );
  const desktop = await launchDesktop({
    serverUrl: backend.serverUrl,
    recordDir,
    env: { HOME: machineHome, OMNIGENT_CONFIG_HOME: stateDir },
    preload,
  });
  let sessionIsLocal = true;
  try {
    await desktop.window.route(/\/v1\/sessions\/[a-f0-9]+(?:\?.*)?$/, async (route) => {
      if (route.request().method() !== "GET") return route.continue();
      const response = await route.fetch();
      const body = await response.json();
      const local = body.id === backend.sessionId && sessionIsLocal;
      await route.fulfill({
        response,
        json: { ...body, host_id: local ? THIS_MACHINE_HOST_ID : "b".repeat(32) },
      });
    });
  } catch (error) {
    // The caller only cleans up a desktop this helper returns.
    await desktop.electronApp.close().catch(() => {});
    await desktop.stopDisplayCapture().catch(() => {});
    fs.rmSync(desktop.userDataDir, { recursive: true, force: true });
    throw error;
  }
  return {
    desktop,
    setSessionIsLocal: (value) => {
      sessionIsLocal = value;
    },
  };
}

async function sessionRailDiagnostics(window) {
  const state = { animationFrame: false };
  let deadline;
  const nativeState = (async () => {
    const nativeWindow = await desktopBrowserWindow(window);
    try {
      state.native = await nativeWindow.evaluate((win) => ({
        windowId: win.id,
        webContentsId: win.webContents.id,
        visible: win.isVisible(),
        minimized: win.isMinimized(),
        focused: win.isFocused(),
        bounds: win.getBounds(),
      }));
    } finally {
      await nativeWindow.dispose();
    }
  })().catch((error) => {
    state.nativeError = error.message;
  });
  const rendererState = (async () => {
    state.renderer = await window.evaluate(() => {
      const toggle = document.querySelector('[data-component-id="chat.header.toggle_right_panel"]');
      const style = toggle && getComputedStyle(toggle);
      return {
        visibilityState: document.visibilityState,
        focused: document.hasFocus(),
        viewport: { width: innerWidth, height: innerHeight },
        toggle: toggle && {
          name: toggle.getAttribute("aria-label"),
          display: style.display,
          visibility: style.visibility,
          rect: toggle.getBoundingClientRect().toJSON(),
          isConnected: toggle.isConnected,
        },
      };
    });
    state.animationFrame = await window.evaluate(
      () =>
        new Promise((resolve) => {
          const frame = requestAnimationFrame(() => {
            clearTimeout(timer);
            resolve(true);
          });
          const timer = setTimeout(() => {
            cancelAnimationFrame(frame);
            resolve(false);
          }, 1000);
        }),
    );
  })().catch((error) => {
    state.rendererError = error.message;
  });
  try {
    await Promise.race([
      Promise.all([nativeState, rendererState]),
      new Promise((resolve) => {
        deadline = setTimeout(resolve, 1250);
      }),
    ]);
  } finally {
    clearTimeout(deadline);
  }
  return state;
}

/** Open a session with its workspace rail expanded. */
async function openSessionRail(window, serverUrl, sessionId) {
  try {
    await window.goto(`${serverUrl}/c/${sessionId}`);
    const nativeWindow = await desktopBrowserWindow(window);
    try {
      await nativeWindow.evaluate((win) => {
        if (win.isMinimized()) win.restore();
        win.show();
        win.focus();
      });
    } finally {
      await nativeWindow.dispose();
    }
    const painted = await window.waitForFunction(
      () =>
        new Promise((resolve) => {
          if (document.visibilityState !== "visible") {
            resolve(false);
            return;
          }
          requestAnimationFrame(() => {
            requestAnimationFrame(() => resolve(document.visibilityState === "visible"));
          });
        }),
      null,
      { timeout: 15_000 },
    );
    await painted.dispose();
    await window.getByRole("button", { name: /^(Expand|Collapse) right panel$/ }).waitFor();
    const collapse = window.getByRole("button", { name: "Collapse right panel", exact: true });
    if (!(await collapse.isVisible())) {
      await window.getByRole("button", { name: "Expand right panel", exact: true }).click();
    }
    await window.getByRole("button", { name: "Open new", exact: true }).waitFor();
  } catch (error) {
    const details = `\nSession rail state: ${JSON.stringify(await sessionRailDiagnostics(window))}`;
    const stack = error.stack;
    error.message += details;
    if (stack) error.stack = stack + details;
    throw error;
  }
}

/** Open a session and add a Browser tab from the workspace rail's "Open new" menu. */
async function openSessionBrowserTab(window, serverUrl, sessionId) {
  await openSessionRail(window, serverUrl, sessionId);
  await window.getByRole("button", { name: "Open new", exact: true }).click();
  await window.getByRole("menuitem", { name: "Browser", exact: true }).click();
}

module.exports = {
  THIS_MACHINE_HOST_ID,
  launchThisMachineDesktop,
  openSessionBrowserTab,
  openSessionRail,
};
