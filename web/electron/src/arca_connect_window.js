"use strict";

/**
 * The Arca connect console: a modal window owned by the shell, used in place of
 * a native consent dialog. It shows the exact `arca ssh` command that will run
 * and, after the user confirms, streams its live stdout/stderr into an embedded
 * terminal pane.
 *
 * Trust model: this window is created by the main process and loads a bundled
 * file:// page with its own narrow preload. The server-served page can neither
 * draw over it, forge a click in it, nor reach its IPC channels, so a Confirm
 * click here carries the same authority the native dialog had (see
 * confirmHostEnrollment for why consent must live outside the server's page).
 * Confirm/cancel messages are accepted only from this window's own webContents.
 *
 * All Electron surfaces are injected so the flow is unit-testable.
 */

/** Channels between this window's preload and main. */
const CONFIRM_CHANNEL = "arca-connect:confirm";
const CANCEL_CHANNEL = "arca-connect:cancel";
const RESIZE_CHANNEL = "arca-connect:resize";
const CONTENT_WIDTH = 560;
const POPUP_WIDTH = 360;
const POPUP_SHADOW_INSET = 16;
const MIN_CONTENT_HEIGHT = 300;
const RUNNING_CONTENT_HEIGHT = 320;
const SUCCESS_CONTENT_HEIGHT = 200;
const MAX_CONTENT_HEIGHT = 1200;
const { arcaTarget } = require("./arcaIdentity");

/**
 * @param {{
 *   BrowserWindow: typeof import("electron").BrowserWindow,
 *   ipcMain: import("electron").IpcMain,
 *   screen?: import("electron").Screen,
 *   pagePath: string,
 *   preloadPath: string,
 *   readAppearance?: (parent: unknown) => Promise<object | null> | undefined,
 *   startConnect: (serverUrl: string, onOutput: (text: string) => void) =>
 *     ReturnType<typeof import("./arca").startArcaConnect>,
 *   commandLine: (serverUrl: string) => string,
 *   startLogin: (serverUrl: string) => ReturnType<typeof import("./arca").startArcaLogin>,
 *   loginCommandLine: (serverUrl: string) => string,
 *   attachContextMenu: (win: import("electron").BrowserWindow) => void,
 *   log?: (message: string) => void,
 * }} deps
 * @returns {{ run: (parentWin: unknown, serverUrl: string, options?: { reason?: "preview-reconnect" }) => Promise<object> }}
 */
function createArcaConnectFlow({
  BrowserWindow,
  ipcMain,
  screen,
  pagePath,
  preloadPath,
  readAppearance,
  startConnect,
  commandLine,
  startLogin,
  loginCommandLine,
  attachContextMenu,
  log = () => {},
}) {
  /**
   * Button routing, keyed by the console window's webContents id and kept
   * for the window's WHOLE life (not the run's): the post-run "Close" click
   * must still route after the result promise settled. Only messages from a
   * registered console's own webContents are honored — a server page
   * (different webContents) can't spoof consent.
   * @type {Map<number, { win: Electron.BrowserWindow, phase: () => string, onConfirm: () => void, onCancel: () => void }>}
   */
  const consoles = new Map();
  /**
   * The in-flight run's window + shared outcome promise, or null. One run at
   * a time — a second run() while it exists re-attaches (focuses the window,
   * shares the outcome) instead of failing, so a refreshed SPA can always get
   * back to an in-flight connect.
   */
  let activeRun = null;

  ipcMain.on(CONFIRM_CHANNEL, (event) => {
    consoles.get(event.sender.id)?.onConfirm();
  });
  ipcMain.on(CANCEL_CHANNEL, (event) => {
    consoles.get(event.sender.id)?.onCancel();
  });
  ipcMain.on(RESIZE_CHANNEL, (event, payload) => {
    const consoleState = consoles.get(event.sender.id);
    const consoleWindow = consoleState?.win;
    const measured = Number(payload?.height);
    if (
      !consoleWindow ||
      !consoleState.initialized() ||
      !Number.isFinite(measured) ||
      measured <= 0
    )
      return;
    const compact = consoleState.phase() !== "asking";
    const minimum =
      consoleState.phase() === "done"
        ? SUCCESS_CONTENT_HEIGHT
        : compact
          ? RUNNING_CONTENT_HEIGHT
          : MIN_CONTENT_HEIGHT;
    const height = Math.min(
      compact ? consoleState.maxPopupHeight() : MAX_CONTENT_HEIGHT,
      Math.max(minimum, Math.ceil(measured)),
    );
    try {
      if (!consoleWindow.isDestroyed()) {
        if (compact) {
          consoleState.dock(
            height,
            !(payload?.interactive === true && consoleState.phase() === "running"),
          );
        } else consoleState.center(height);
        if (!consoleWindow.isVisible?.()) consoleWindow.show();
      }
    } catch {
      // Window mid-teardown; content sizing is best-effort.
    }
  });

  /**
   * Open the console over `parentWin` and drive one connect to `serverUrl`.
   * Resolves with the connect result: `{ ok: false }` (not approved) when the
   * user cancels or closes before confirming; the command's own result after
   * a confirmed run. The window stays open after a run so the user can read
   * the output; the promise resolves as soon as the command settles.
   *
   * @param {unknown} parentWin
   * @param {string} serverUrl
   * @param {{ reason?: "preview-reconnect" }} [options]
   */
  function run(parentWin, serverUrl, options = {}) {
    // Re-attach: an in-flight console survives an SPA refresh (it's a shell
    // window), so a repeat click surfaces it and awaits the same outcome
    // rather than erroring with "already in progress".
    if (activeRun) {
      if (activeRun.target !== arcaTarget(serverUrl)) {
        return Promise.resolve({
          ok: false,
          error: "An Arca connection to another server is in progress. Try again when it finishes.",
        });
      }
      try {
        if (!activeRun.win.isDestroyed()) {
          activeRun.updateReason(options.reason);
          activeRun.win.show();
          activeRun.win.focus();
        }
      } catch {
        // Window mid-teardown; the shared promise still settles.
      }
      return activeRun.promise;
    }
    const promise = new Promise((resolve) => {
      // The renderer measures consent and terminal content to size the window.
      const win = new BrowserWindow({
        parent: parentWin ?? undefined,
        modal: false,
        frame: false,
        transparent: true,
        hasShadow: false,
        roundedCorners: false,
        backgroundColor: "#00000000",
        width: CONTENT_WIDTH,
        height: MIN_CONTENT_HEIGHT,
        useContentSize: true,
        minimizable: false,
        maximizable: false,
        fullscreenable: false,
        resizable: false,
        show: false,
        title: options.reason === "preview-reconnect" ? "Reconnect Arca" : "Connect Arca",
        webPreferences: {
          preload: preloadPath,
          contextIsolation: true,
          nodeIntegration: false,
          sandbox: true,
        },
      });
      attachContextMenu(win);

      // Captured now: webContents is unreadable after the window is destroyed,
      // and the closed handler needs the id to unregister the console.
      const consoleId = win.webContents.id;
      let phase = "asking";
      let popupContentHeight = RUNNING_CONTENT_HEIGHT;
      let loginAttempted = false;
      let connect = null;
      let settled = false;
      let lastResult = null;
      let appearance = null;
      let initialized = false;
      let scrimVisible = true;
      const scrim = Promise.resolve(
        parentWin?.webContents?.insertCSS?.(`
          :root:not(:has(.omnigent-app))::after,
          .omnigent-app > .text-foreground::after {
            content: "" !important;
            position: fixed !important;
            inset: 0 !important;
            z-index: 2147483647 !important;
            isolation: isolate !important;
            background: color-mix(in srgb, var(--background) 70%, transparent) !important;
            backdrop-filter: blur(var(--blur-xs, 4px)) !important;
          }
        `),
      ).catch(() => null);
      const removeScrim = () => {
        if (!scrimVisible) return;
        scrimVisible = false;
        void scrim
          .then((key) => {
            if (key && !parentWin.isDestroyed?.()) {
              return parentWin.webContents.removeInsertedCSS(key);
            }
          })
          .catch(() => {});
      };
      const center = (height = win.getContentBounds?.().height ?? MIN_CONTENT_HEIGHT) => {
        if (win.isDestroyed()) return;
        const anchor = parentWin?.getContentBounds?.() ?? screen?.getPrimaryDisplay?.().workArea;
        win.setContentSize(CONTENT_WIDTH, height);
        if (anchor) {
          win.setPosition(
            Math.round(anchor.x + (anchor.width - CONTENT_WIDTH) / 2),
            Math.round(anchor.y + (anchor.height - height) / 2),
          );
        }
      };
      const maxPopupHeight = () => {
        const anchor = parentWin?.getContentBounds?.() ?? win.getContentBounds?.();
        const workArea =
          (anchor && screen?.getDisplayMatching?.(anchor)?.workArea) ??
          screen?.getPrimaryDisplay?.().workArea;
        return workArea ? Math.floor(workArea.height * 0.8) : MAX_CONTENT_HEIGHT;
      };
      const dock = (height = popupContentHeight, animate = true) => {
        const anchor = parentWin?.getContentBounds?.() ?? screen?.getPrimaryDisplay?.().workArea;
        if (win.isDestroyed()) return;
        popupContentHeight = height;
        const windowWidth = POPUP_WIDTH + POPUP_SHADOW_INSET * 2;
        const windowHeight = height + POPUP_SHADOW_INSET * 2;
        if (!anchor) {
          win.setContentSize(windowWidth, windowHeight, animate);
          return;
        }
        const workArea = screen?.getDisplayMatching?.(anchor).workArea ?? anchor;
        const right = Math.min(anchor.x + anchor.width, workArea.x + workArea.width);
        const bottom = Math.min(anchor.y + anchor.height, workArea.y + workArea.height);
        const bounds = {
          x: Math.max(workArea.x, right - windowWidth),
          y: Math.max(workArea.y, bottom - windowHeight),
          width: windowWidth,
          height: windowHeight,
        };
        win.setBounds(bounds, animate);
      };
      const followParent = () => {
        if (phase === "asking") center();
        else dock();
      };
      parentWin?.on?.("move", followParent);
      parentWin?.on?.("resize", followParent);
      const sendInit = (reason) => {
        try {
          if (win.isDestroyed()) return;
          win.setTitle?.(reason === "preview-reconnect" ? "Reconnect Arca" : "Connect Arca");
          win.webContents.send("arca-connect:init", {
            serverUrl,
            command: commandLine(serverUrl),
            reason: reason ?? null,
            appearance,
          });
        } catch {
          // Window torn down mid-send; the close handler settles the flow.
        }
      };
      const settle = (result) => {
        if (settled) return;
        settled = true;
        activeRun = null;
        resolve(result);
      };

      const send = (channel, payload) => {
        try {
          if (!win.isDestroyed()) win.webContents.send(channel, payload);
        } catch {
          // Window torn down mid-send; the close handler settles the flow.
        }
      };

      const runCommand = (login = false) => {
        removeScrim();
        phase = "running";
        connect = login
          ? startLogin(serverUrl)
          : startConnect(serverUrl, (text) => send("arca-connect:output", text));
        send("arca-connect:started", {
          login,
          command: login ? loginCommandLine(serverUrl) : commandLine(serverUrl),
        });
        void connect.promise.then((result) => {
          // Closing the console must not start the next command after a late exit.
          if (settled) return;
          if (login && result.ok) {
            runCommand();
            return;
          }
          // The user's Connect click covers sign-in, so it starts without its own prompt.
          if (!login && result.authError && !loginAttempted) {
            loginAttempted = true;
            log(`arca connect: ${serverUrl} needs sign-in; starting it`);
            runCommand(true);
            return;
          }
          phase = result.ok === true ? "done" : "failed";
          send("arca-connect:done", {
            ok: result.ok === true,
            error: result.ok === true ? null : (result.error ?? "Connecting to Arca failed."),
          });
          lastResult = { ...result, shownInConsole: true };
          if (result.ok === true) settle(lastResult);
        });
      };

      consoles.set(consoleId, {
        win,
        phase: () => phase,
        initialized: () => initialized,
        center,
        dock,
        maxPopupHeight,
        onConfirm: () => {
          if (phase !== "asking" && phase !== "failed") return;
          loginAttempted = false;
          lastResult = null;
          log(`arca connect: user confirmed; running against ${serverUrl}`);
          runCommand();
        },
        onCancel: () => {
          // Cancel button (or Close after a run) — just close; the close
          // handler owns settling so both paths behave identically.
          try {
            win.close();
          } catch {
            // Already closing.
          }
        },
      });

      win.on("closed", () => {
        removeScrim();
        parentWin?.removeListener?.("move", followParent);
        parentWin?.removeListener?.("resize", followParent);
        consoles.delete(consoleId);
        if (phase === "running" && connect) {
          // Closing mid-run kills the command: an unwatched enrollment must
          // not keep executing after its console is gone.
          log("arca connect: console closed mid-run; canceling");
          connect.cancel();
          // The canceled command's exit settles via the promise above; as a
          // belt-and-brace, settle here too (settle() is idempotent).
          settle({ ok: false, canceled: true, error: "Connecting to Arca was canceled." });
          return;
        }
        if (lastResult) {
          settle(lastResult);
          return;
        }
        // Declining the console is a deliberate user choice, not a failure —
        // `canceled` tells the picker to stay silent instead of rendering a
        // red error with a retry.
        settle({ ok: false, canceled: true, error: "Connecting Arca wasn't approved." });
      });

      // did-finish-load fires after the page's top-level script ran, so its
      // IPC listeners exist before init arrives (ready-to-show can race them).
      win.webContents.once("did-finish-load", () => {
        const initialize = (snapshot) => {
          appearance = snapshot ?? null;
          initialized = true;
          sendInit(options.reason);
        };
        if (readAppearance) {
          void Promise.resolve()
            .then(() => readAppearance(parentWin))
            .then(initialize, (error) => {
              log(`Connection appearance unavailable: ${error.message}`);
              initialize(null);
            });
        } else {
          initialize(null);
        }
      });
      void win.loadFile(pagePath);
      activeRun = {
        win,
        promise: null,
        target: arcaTarget(serverUrl),
        updateReason: (reason) => {
          if (phase === "asking") sendInit(reason);
        },
      };
    });
    if (activeRun) activeRun.promise = promise;
    return promise;
  }

  return { run };
}

module.exports = {
  CANCEL_CHANNEL,
  CONFIRM_CHANNEL,
  RESIZE_CHANNEL,
  CONTENT_WIDTH,
  POPUP_WIDTH,
  POPUP_SHADOW_INSET,
  MIN_CONTENT_HEIGHT,
  RUNNING_CONTENT_HEIGHT,
  SUCCESS_CONTENT_HEIGHT,
  MAX_CONTENT_HEIGHT,
  createArcaConnectFlow,
};
