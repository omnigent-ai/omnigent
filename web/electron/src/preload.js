// Electron preload — the ONLY bridge between the remote SPA (untrusted) and
// the main process. Runs with contextIsolation, so we expose a tiny, frozen
// API via contextBridge rather than leaking `ipcRenderer` or Node into the
// page. Two consumers:
//
//   1. window.omnigentDesktop — read by the web app's nativeBridge.ts
//      (badge + notifications). Its `kind: "electron"` field is the
//      feature-detection discriminator.
//   2. window.omnigentSetup — used only by the bundled setup page to
//      persist/read the server URL.
//
// The same preload is attached to both the setup page and the remote SPA;
// each side only touches the bridge it needs.

"use strict";

const { contextBridge, ipcRenderer, webFrame, webUtils } = require("electron");

// Native window controls stay in window pixels while the page zooms.
if (process.platform === "darwin") {
  const setFullScreenAttribute = (fullScreen) => {
    document.documentElement.toggleAttribute("data-electron-full-screen", fullScreen === true);
  };
  const syncTitlebarZoom = () => {
    document.documentElement.style.setProperty(
      "--omnigent-electron-zoom",
      String(webFrame.getZoomFactor()),
    );
  };
  window.addEventListener(
    "DOMContentLoaded",
    () => {
      syncTitlebarZoom();
      void ipcRenderer
        .invoke("omnigent:is-full-screen")
        .then(setFullScreenAttribute)
        .catch(() => {});
    },
    { once: true },
  );
  window.addEventListener("resize", syncTitlebarZoom);
  ipcRenderer.on("omnigent:full-screen-changed", (_event, fullScreen) => {
    setFullScreenAttribute(fullScreen);
  });
}

/** A shortcut id for the shell to check; anything else names the default "show". */
function shortcutId(id) {
  return typeof id === "string" ? id : undefined;
}

// Collapse the update states the in-page UpdateBanner renders on
// (available / downloading / downloaded / error-security) to `idle` so the server page can
// never show a banner — that UI is shell-owned (the corner overlay). Kept here
// (not main) so it applies uniformly to getStatus + every onStatus push, and
// so error-security still reaches Settings as idle+lastError (which it shows).
function bannerSafe(status) {
  if (
    status &&
    (status.state === "available" ||
      status.state === "downloading" ||
      status.state === "downloaded" ||
      status.state === "error-security")
  ) {
    return status.lastError ? { state: "idle", lastError: status.lastError } : { state: "idle" };
  }
  return status;
}

// Native integrations for the SPA: a dock/taskbar badge and OS notifications.
// Numbers/strings only so the values survive contextBridge's structured-clone
// boundary.
// Annotate and Draw (designTools.js): open and stop a tool's overlay on a view, and its page
// operations and captures. A test run can leave them out, to stand in for an older shell.
const designTools =
  process.env?.OMNIGENT_DESKTOP_LEGACY_DESIGN_MODE === "1"
    ? {}
    : {
        browserDesignTools: (args) => ipcRenderer.invoke("omnigent:browser-design-tools", args),
        /** Main ended a view's opening (its page went): `{ viewId, type: "ended", session, reason }`. */
        onBrowserDesignToolsEvent: (callback) => {
          const listener = (_event, payload) => callback(payload);
          ipcRenderer.on("browser-design-tools-event", listener);
          return () => ipcRenderer.removeListener("browser-design-tools-event", listener);
        },
      };

/**
 * The floating panel's launch-note subscriptions in a main window. The shell hears the first
 * subscriber come and the last one go; each subscription's unsubscribe runs once.
 */
function launchNoteSubscriber() {
  const subscriptions = new Set();
  return (callback) => {
    if (typeof callback !== "function") return () => {};
    const subscription = {};
    const listener = (_event, noteEvent) => callback(noteEvent);
    ipcRenderer.on("omnigent:floating-composer:launch-note", listener);
    subscriptions.add(subscription);
    if (subscriptions.size === 1) {
      ipcRenderer.send("omnigent:floating-composer:launch-notes", true);
    }
    return () => {
      if (!subscriptions.delete(subscription)) return;
      ipcRenderer.removeListener("omnigent:floating-composer:launch-note", listener);
      if (subscriptions.size === 0) {
        ipcRenderer.send("omnigent:floating-composer:launch-notes", false);
      }
    };
  };
}

// contextBridge can't carry MessagePorts, so each Mac Chrome viewer port is re-posted to the page.
ipcRenderer.on("omnigent:mac-chrome-viewer-port", (event, message) => {
  const attachId = typeof message?.attachId === "string" ? message.attachId : null;
  if (!attachId || event.ports.length !== 1) return;
  window.postMessage({ type: "omnigent:mac-chrome-viewer-port", attachId }, "/", [event.ports[0]]);
});

/** The Chrome browser tab's view of, and sign-ins for, the desktop's Mac Chrome (macChromeViewerIpc.js). */
function macChromeViewerBridge() {
  return {
    // `userId`: the account the page is signed in as, whose own Chrome profile this is.
    attachViewer: (sessionId, viewport, { userId } = {}) =>
      ipcRenderer.invoke("omnigent:mac-chrome:viewer-attach", { sessionId, viewport, userId }),
    signInStatus: ({ userId } = {}) =>
      ipcRenderer.invoke("omnigent:mac-chrome:sign-in-status", { userId }),
    signIn: (startUrl, { userId } = {}) =>
      ipcRenderer.invoke("omnigent:mac-chrome:sign-in-start", { startUrl, userId }),
    cancelSignIn: ({ userId } = {}) =>
      ipcRenderer.invoke("omnigent:mac-chrome:sign-in-cancel", { userId }),
    previewCopySignIns: (domains, { userId } = {}) =>
      ipcRenderer.invoke("omnigent:mac-chrome:copy-sign-ins-preview", { domains, userId }),
    // Its importer takes every site (`all`), so the pane may offer "All sites".
    copyAllSites: true,
    copySignIns: (domains, { userId, all } = {}) =>
      ipcRenderer.invoke("omnigent:mac-chrome:copy-sign-ins", {
        domains,
        userId,
        all: all === true,
      }),
    resetBrowser: ({ userId } = {}) => ipcRenderer.invoke("omnigent:mac-chrome:reset", { userId }),
    // A host Chrome's Okta Verify link, for a session whose host is this Mac; main checks the scheme.
    openOktaVerify: (url) => ipcRenderer.invoke("omnigent:mac-chrome:open-okta-verify", { url }),
  };
}

contextBridge.exposeInMainWorld("omnigentDesktop", {
  kind: "electron",
  /** The desktop's own Mac Chrome for the user's agents and the Chrome browser tab; absent off macOS. */
  macChrome:
    process.platform === "darwin"
      ? {
          version: 1,
          // The Mac's loopback is open to every session; the relay sends no session host.
          loopbackAnyHost: true,
          deviceId: () => ipcRenderer.invoke("omnigent:mac-chrome:device-id"),
          // "get", "ask" (main's own dialog; { again } re-asks after a no) or "revoke".
          consent: (sessionId, op, options = {}) =>
            ipcRenderer.invoke("omnigent:mac-chrome:consent", { sessionId, op, ...options }),
          available: () => ipcRenderer.invoke("omnigent:mac-chrome:available"),
          agent: (request) => ipcRenderer.invoke("omnigent:mac-chrome:agent", request),
          ...macChromeViewerBridge(),
        }
      : undefined,
  /** Paint the dock/taskbar badge; 0 clears it. Fire-and-forget. */
  setBadgeCount: (count) => {
    ipcRenderer.send("omnigent:set-badge-count", count);
  },
  /**
   * Fire an OS notification. Resolves true when shown, false otherwise.
   * @param {{title: string, body?: string, navigatePath?: string}} params
   */
  notify: (params) =>
    ipcRenderer.invoke("omnigent:notify", {
      title: params?.title,
      body: params?.body,
      navigatePath: params?.navigatePath,
    }),
  getNotificationMode: () => ipcRenderer.invoke("omnigent:get-notification-mode"),
  getNotificationSettings: () => ipcRenderer.invoke("omnigent:get-notification-settings"),
  setNotificationSettings: (settings) =>
    ipcRenderer.invoke("omnigent:set-notification-settings", settings),
  previewNotificationSound: (name) =>
    ipcRenderer.invoke("omnigent:preview-notification-sound", name),
  openNotificationSettings: () => ipcRenderer.invoke("omnigent:open-notification-settings"),
  onNotificationModeChanged: (callback) => {
    const listener = (_event, mode) => callback(mode === "always" ? "always" : "when-away");
    ipcRenderer.on("omnigent:notification-mode-changed", listener);
    return () => ipcRenderer.removeListener("omnigent:notification-mode-changed", listener);
  },
  /**
   * Subscribe to OS-notification clicks. The main process sends the in-app
   * path the clicked notification carried, which we forward to the SPA so it
   * can route there. Returns an unsubscribe function.
   * @param {(path: string) => void} callback
   * @returns {() => void}
   */
  onNotificationActivated: (callback) => {
    const listener = (_event, path) => {
      // Defense-in-depth: only forward in-app, same-origin paths. A leading
      // "/" rejects absolute/cross-origin URLs and `javascript:` shapes before
      // the renderer routes on the value, even if main ever sends junk.
      if (typeof path === "string" && path.startsWith("/")) callback(path);
    };
    ipcRenderer.on("omnigent:notification-activated", listener);
    return () => ipcRenderer.removeListener("omnigent:notification-activated", listener);
  },
  /**
   * Subscribe to in-app navigation from the main process. Native menu actions
   * and same-server deep links send a basename-less path so the SPA can route
   * in place without reloading. Returns an unsubscribe function.
   * @param {(path: string) => void} callback
   * @returns {() => void}
   */
  onOpenPath: (callback) => {
    const listener = (_event, path) => {
      // Defense-in-depth: only forward in-app, same-origin paths. A leading
      // "/" rejects absolute/cross-origin URLs and `javascript:` shapes before
      // the renderer routes on the value, even if main ever sends junk.
      if (typeof path === "string" && path.startsWith("/")) callback(path);
    };
    ipcRenderer.on("omnigent:open-path", listener);
    return () => ipcRenderer.removeListener("omnigent:open-path", listener);
  },
  /**
   * Subscribe to the find bar opening (Cmd/Ctrl+F or Edit > Find…), so the
   * page can render content it would otherwise virtualize away. Returns an
   * unsubscribe function.
   * @param {() => void} callback
   * @returns {() => void}
   */
  onFindOpened: (callback) => {
    const listener = () => callback();
    ipcRenderer.on("omnigent:find-opened", listener);
    return () => ipcRenderer.removeListener("omnigent:find-opened", listener);
  },
  /**
   * Subscribe to native menu commands for this window (Close, New Terminal,
   * New Browser Tab, Pin/Archive Session). `browserViewId` names the embedded
   * browser view that held focus when Close fired, else null; `quitDetail` says
   * what Quit stops, for its prompt. Returns an unsubscribe function.
   * @param {(payload: {command: string, browserViewId: string | null, closingQuits: boolean, quitDetail: string | null}) => void} callback
   * @returns {() => void}
   */
  onDesktopCommand: (callback) => {
    const listener = (_event, payload) => {
      if (!payload || typeof payload.command !== "string") return;
      callback({
        command: payload.command,
        browserViewId: typeof payload.browserViewId === "string" ? payload.browserViewId : null,
        closingQuits: payload.closingQuits === true,
        quitDetail: typeof payload.quitDetail === "string" ? payload.quitDetail : null,
      });
    };
    ipcRenderer.on("omnigent:desktop-command", listener);
    return () => ipcRenderer.removeListener("omnigent:desktop-command", listener);
  },
  /**
   * Report which menu commands this page can act on right now, plus the open
   * session's pin/archive state, so the native menu can enable and label them.
   * Fire-and-forget.
   * @param {{commands: string[], sessionPinned: boolean, sessionArchived: boolean, pickListFocused?: boolean}} state
   */
  setDesktopCommandState: (state) => {
    ipcRenderer.send("omnigent:set-desktop-command-state", {
      commands: Array.isArray(state?.commands) ? state.commands.map(String) : [],
      sessionPinned: state?.sessionPinned === true,
      sessionArchived: state?.sessionArchived === true,
      pickListFocused: state?.pickListFocused === true,
    });
  },
  /**
   * Report the conversation this page is showing, once it has loaded for the
   * signed-in user; null when it shows none. Fire-and-forget.
   * @param {string | null} conversationId
   */
  reportConversationShown: (conversationId) => {
    ipcRenderer.send(
      "omnigent:conversation-shown",
      typeof conversationId === "string" ? conversationId : null,
    );
  },
  /**
   * The menu commands this shell routes to the page, so it can leave their chords to the menu.
   * Kept equal to DESKTOP_COMMANDS in desktopCommands.js, which a sandboxed preload can't load.
   */
  desktopCommands: Object.freeze([
    "close",
    "new-terminal",
    "new-browser-tab",
    "archive-session",
    "toggle-pin-session",
    "fork-session",
    "go-back",
    "go-forward",
    "reload",
    "focus-address-bar",
    "reopen-closed-tab",
    "previous-tab",
    "next-tab",
    "quit",
  ]),
  /** Close this window once the page has confirmed. Resolves whether it closed. */
  closeWindow: () => ipcRenderer.invoke("omnigent:close-window"),
  /** Open a session in its own window on this server. Resolves whether it opened. */
  openSessionWindow: (sessionId) => ipcRenderer.invoke("omnigent:open-session-window", sessionId),
  /** Quit once the page's prompt has confirmed; `dontAskAgain` turns that prompt off. */
  confirmQuit: (options) =>
    ipcRenderer.invoke("omnigent:confirm-quit", { dontAskAgain: options?.dontAskAgain === true }),
  // macOS ships system Dictation; elsewhere the composer mic needs server dictation.
  ...(process.platform === "darwin"
    ? {
        /** Start macOS Dictation in the focused field. Resolves whether it started. */
        startSystemDictation: () => ipcRenderer.invoke("omnigent:start-system-dictation"),
      }
    : {}),
  /**
   * A system-wide shortcut by id: "show" (Show Omnigent from anywhere, off by default, and
   * the default id) or "floatingComposer" (the New Agent panel, macOS).
   */
  getGlobalShortcut: (id) => ipcRenderer.invoke("omnigent:get-global-shortcut", shortcutId(id)),
  /**
   * Saves `{ enabled, accelerator }`, or turns the shortcut off for `{ enabled: false }`,
   * keeping the saved chord. Resolves `{ ok, setting?, error? }`; `ok: false` means the
   * saved setting is unchanged.
   */
  setGlobalShortcut: ({ enabled, accelerator } = {}, id) =>
    ipcRenderer.invoke(
      "omnigent:set-global-shortcut",
      enabled !== true && accelerator === undefined
        ? { enabled: false }
        : { enabled: enabled === true, accelerator: String(accelerator ?? "") },
      shortcutId(id),
    ),
  /**
   * Takes the next chord in the shell, before the page's shortcuts and the menu see it.
   * Resolves its accelerator, or null when Escape or the cancel call ends recording.
   */
  recordGlobalShortcut: (id) =>
    ipcRenderer.invoke("omnigent:record-global-shortcut", shortcutId(id)),
  cancelGlobalShortcutRecording: () =>
    ipcRenderer.invoke("omnigent:cancel-global-shortcut-recording"),
  /** The opt-in "widen window for the right sidebar" setting and the page's sidebar reports. */
  rightSidebarWindow: {
    /** Resolves whether the setting is on. */
    getWidensWindow: () => ipcRenderer.invoke("omnigent:get-right-sidebar-widens-window"),
    /** Resolves false when the shell couldn't save it. */
    setWidensWindow: (enabled) =>
      ipcRenderer.invoke("omnigent:set-right-sidebar-widens-window", enabled === true),
    /** The user opened the right sidebar, `width` CSS px wide. Fire-and-forget. */
    opened: (width) =>
      ipcRenderer.send("omnigent:right-sidebar-visibility", { open: true, width: Number(width) }),
    /** The user closed the right sidebar. Fire-and-forget. */
    closed: () => ipcRenderer.send("omnigent:right-sidebar-visibility", { open: false }),
    /** Forget the previous session's growth without resizing the window. */
    reset: () => ipcRenderer.send("omnigent:right-sidebar-visibility", { reset: true }),
  },
  /** The runner picked during onboarding for this server ("local" |
   *  "remote"), returned once, else null. */
  takeOnboardingRunner: () => ipcRenderer.invoke("omnigent:take-onboarding-runner"),
  /**
   * Server picker data: the current origin plus organization-provided and
   * recently-connected server URLs. Resolves null off a connected server.
   */
  getServerPicker: () => ipcRenderer.invoke("omnigent:get-server-picker"),
  /**
   * Re-point this window to a URL returned by getServerPicker (anything else
   * rejects in the main process).
   */
  switchServer: (url) => ipcRenderer.invoke("omnigent:switch-server", url),
  /** Sign this window's server out; every window on it returns to the setup page. */
  signOutOfServer: () => ipcRenderer.invoke("omnigent:sign-out-of-server"),
  /** Return this window to the bundled "connect to server" setup page. */
  openServerSetup: () => {
    ipcRenderer.send("omnigent:open-server-setup");
  },
  /** Reveal one of this machine's files in the OS file manager. */
  revealFile: (hostId, path) => ipcRenderer.invoke("omnigent:reveal-file", hostId, path),
  /** OS folder chooser on this machine; resolves the chosen path, or null on cancel. */
  chooseDirectory: (defaultPath) => ipcRenderer.invoke("omnigent:choose-directory", defaultPath),
  /**
   * This machine's path for a File dropped from the OS file manager. Resolves
   * "" when it has none or the page isn't the pinned server.
   */
  getPathForFile: (file) =>
    ipcRenderer.invoke("omnigent:dropped-file-path", webUtils.getPathForFile(file)),
  /**
   * The own paths of Files dropped on a terminal whose session runs on this machine, in drop
   * order, or a refusal code. Only real Files are passed; main checks the host and the items.
   */
  terminalLocalPaths: ({ requestId, sessionHostId, files } = {}) => {
    const items = Array.isArray(files) ? files : [];
    if (items.length === 0 || !items.every((item) => item instanceof File)) {
      return Promise.resolve({ ok: false, refused: "invalid_request" });
    }
    return ipcRenderer.invoke("omnigent:terminal-local-paths", {
      requestId,
      sessionHostId,
      paths: items.map((item) => webUtils.getPathForFile(item)),
    });
  },
  /** Stop a terminalLocalPaths request this page started. */
  cancelTerminalLocalPaths: (requestId) => {
    ipcRenderer.send("omnigent:terminal-local-paths-cancel", requestId);
  },
  /**
   * This machine's identity — `{ cliInstalled, hostId }` — read from local
   * config with no subprocess, so it's instant. Lets the SPA recognize "this
   * machine" in the server's host list.
   */
  getHostIdentity: () => ipcRenderer.invoke("omnigent:host-get-identity"),
  /**
   * Start / stop / restart this machine's host daemon for the window's server.
   * Resolves a `{ ok, error? }` result.
   * @param {"start" | "stop" | "restart"} action
   */
  controlHost: (action) => ipcRenderer.invoke("omnigent:host-control", action),
  /** Remote hosts trusted for localhost previews, as `{ server_url, host_id }` entries. */
  getTrustedRemoteHosts: () => ipcRenderer.invoke("omnigent:get-trusted-remote-hosts"),
  /** Trust one remote host for localhost previews; resolves `{ ok, hosts?, error? }`. */
  addTrustedRemoteHost: (serverUrl, hostId) =>
    ipcRenderer.invoke("omnigent:add-trusted-remote-host", serverUrl, hostId),
  /** Remove one trusted remote host; resolves `{ ok, hosts?, error? }`. */
  removeTrustedRemoteHost: (serverUrl, hostId) =>
    ipcRenderer.invoke("omnigent:remove-trusted-remote-host", serverUrl, hostId),
  /**
   * Desktop feature gates the server can't know about: currently
   * `{ databricksInternalFeatures }` from macOS Managed Preferences, scoped
   * to the window's server (true only on managed servers).
   * Resolves null off a connected server.
   */
  getDesktopFeatures: () => ipcRenderer.invoke("omnigent:get-desktop-features"),
  /**
   * The floating New Agent panel, usable when getDesktopFeatures() reports
   * `floatingComposer` (macOS). A main window's page announces it can render the panel;
   * the panel's own page dismisses itself and opens what it launched in a main window.
   */
  floatingComposer: {
    /** From a main window: this document can render the panel (version 1) for its server. */
    announceSupport: (version) => ipcRenderer.send("omnigent:floating-composer:announce", version),
    /** From the panel: hide it, keeping its draft. */
    dismiss: () => ipcRenderer.send("omnigent:floating-composer:dismiss"),
    /** From the panel: its composer rendered, so the shell can show it without a loading state. */
    ready: () => ipcRenderer.send("omnigent:floating-composer:ready"),
    /**
     * To the panel: it came on screen or took the keyboard again, so its prompt should too.
     * Returns an unsubscribe function.
     */
    onShown: (callback) => {
      if (typeof callback !== "function") return () => {};
      const listener = () => callback();
      ipcRenderer.on("omnigent:floating-composer:shown", listener);
      return () => ipcRenderer.removeListener("omnigent:floating-composer:shown", listener);
    },
    /**
     * From the panel: open `/c/<id>` or a page it links to in a main window of its server, then
     * hide. The second argument is retired and always null; a launch's `note` is shown in the
     * window while the panel posts the message. Resolves `{ ok: true }`, or
     * `{ ok: false, error: "not-composer" | "bad-path" | "window-loading" }`.
     */
    openInMainWindow: (path, _message, note) =>
      ipcRenderer.invoke(
        "omnigent:floating-composer:open-in-main-window",
        path,
        null,
        note ?? null,
      ),
    /**
     * From a main window: subscribes to the launch notes main sends it, each before the route it
     * opens, and to their withdrawals. Returns an unsubscribe function.
     */
    onLaunchNote: launchNoteSubscriber(),
    /** From the panel: its message was posted, so the server's copy takes the note's place. */
    settleLaunchNote: (sessionId, stableId) =>
      ipcRenderer.send("omnigent:floating-composer:launch-note-settle", { sessionId, stableId }),
    /** From the panel: the launch gave up on its message, so its note leaves the window. */
    withdrawLaunchNote: (sessionId, stableId) =>
      ipcRenderer.send("omnigent:floating-composer:launch-note-withdraw", { sessionId, stableId }),
    /** From the panel: its native file picker opened or closed. */
    filePicker: (state) =>
      ipcRenderer.send(
        "omnigent:floating-composer:file-picker",
        state === "open" ? "open" : "closed",
      ),
  },
  /**
   * Connect the user's Arca instance to the window's
   * server as a host, via `arca ssh`. Native consent is asked in the main
   * process. Resolves a `{ ok, error?, authError? }` result.
   */
  connectArcaHost: () => ipcRenderer.invoke("omnigent:arca-connect"),
  // Windows' built-in ssh can't share one connection, so it gets this later.
  ...(process.platform === "win32"
    ? {}
    : {
        /**
         * Connect a machine the user reaches over SSH to the window's server as
         * a host. Consent and ssh prompts happen in a shell-owned window.
         * Resolves `{ ok, error?, canceled?, identity? }`.
         */
        connectSshHost: (destination) => ipcRenderer.invoke("omnigent:ssh-connect", destination),
      }),
  // Main checks a socket's owner before using it, which Windows can't report.
  ...(process.platform === "win32"
    ? {}
    : {
        /**
         * Send one workspace API call to a session host's socket, named by the
         * server with a token: on this machine, or over SSH. `sshTarget` is an
         * alias main may ask the user to allow, then try and record, if the
         * host has none yet.
         * Resolves `{ status, headers, body }`.
         * @param {{hostId: string, sshTarget?: string, socketPath: string, path: string, headers: Record<string, string>, body: Uint8Array}} request
         */
        workspaceSocketRequest: (request) =>
          ipcRenderer.invoke("omnigent:workspace-socket-request", request),
      }),
  /** Extend the local Arca instance with one of the main process's approved modes. */
  extendArca: (mode) => ipcRenderer.invoke("omnigent:arca-extend", mode),
  /**
   * Renew this machine's dbcert. Resolves a `{ ok, error? }` result.
   */
  refreshDbcert: (options) => ipcRenderer.invoke("omnigent:dbcert-refresh", options),
  /** Check this machine's dbcert without starting sign-in. */
  checkDbcert: () => ipcRenderer.invoke("omnigent:dbcert-check"),

  /**
   * Subscribe to host status-change pings. Fired only on real events (a host
   * child connecting/exiting, or a control action) — never on a timer — so the
   * renderer re-reads what it needs on demand. The callback takes no argument.
   * Returns an unsubscribe function.
   * @param {() => void} callback
   * @returns {() => void}
   */
  onHostStatusChanged: (callback) => {
    const listener = () => callback();
    ipcRenderer.on("omnigent:host-status-changed", listener);
    return () => ipcRenderer.removeListener("omnigent:host-status-changed", listener);
  },
  /**
   * The local `omni` CLI status — `{ installed, path, version, source,
   * installCommand }`. Read-only; lets the in-app Local CLI settings show which
   * binary is in use.
   */
  getCliStatus: () => ipcRenderer.invoke("omnigent:cli-get-status"),
  /**
   * Clear the saved CLI-path override (revert to auto-detection). The SPA can
   * reset but cannot SET a path: choosing a binary is restricted to the trusted
   * setup page, so a connected server can't repoint the CLI at an arbitrary one.
   */
  resetCliPath: () => ipcRenderer.invoke("omnigent:cli-reset-path"),
  // Update bridge for the server page — CONFIG ONLY, by design. Desktop update
  // NOTIFICATIONS are owned by the shell now (a native corner overlay with its
  // own preload + the Server menu). This bridge stays so Settings can still
  // read/write update preferences (mode, auto-install) and trigger a check, but
  // it is BANNER-SAFE: `bannerSafe()` collapses the states the in-page
  // UpdateBanner renders on (available / downloading / downloaded /
  // error-security) down to
  // `idle` before the page sees them. That means NO web bundle — including
  // older shipped ones that still mount the in-page banner — can show a
  // (duplicate) banner, while Settings still gets check progress and errors
  // (error-security is forwarded as idle+lastError, which Settings surfaces).
  updates: {
    getConfig: () => ipcRenderer.invoke("omnigent:get-update-config"),
    getStatus: () => ipcRenderer.invoke("omnigent:get-update-status").then(bannerSafe),
    check: () => ipcRenderer.invoke("omnigent:update-check"),
    download: () => ipcRenderer.invoke("omnigent:update-download"),
    installNow: () => ipcRenderer.invoke("omnigent:update-install"),
    setConfig: (patch) => ipcRenderer.invoke("omnigent:set-update-config", patch),
    onStatus: (callback) => {
      const listener = (_event, status) => callback(bannerSafe(status));
      ipcRenderer.on("omnigent:update-status", listener);
      return () => ipcRenderer.removeListener("omnigent:update-status", listener);
    },
    /** Current shell-owned update-overlay card height in CSS pixels. */
    getOverlayHeight: () => ipcRenderer.invoke("omnigent:get-update-overlay-height"),
    /** Subscribe to overlay height changes; returns an unsubscribe function. */
    onOverlayHeight: (callback) => {
      const listener = (_event, height) => {
        const normalized = Math.max(0, Math.round(Number(height) || 0));
        callback(normalized);
      };
      ipcRenderer.on("omnigent:update-overlay-height", listener);
      return () => ipcRenderer.removeListener("omnigent:update-overlay-height", listener);
    },
  },
  /**
   * Report the web app's resolved color scheme so the shell can mirror it via
   * `nativeTheme.themeSource` — keeping the update overlay, native dialogs, and
   * menus in sync with the in-app theme switcher (not just the OS setting).
   * @param {"light" | "dark" | "system"} scheme
   */
  setColorScheme: (scheme) => ipcRenderer.send("omnigent:set-color-scheme", scheme),

  // ── Embedded browser pane ──────────────────────────────────────────────
  // The relay hook (web/src/hooks/useBrowserAgentRelay.ts) drives a native
  // WebContentsView per conversation through these; all args/results are
  // structured-clone-safe. SECURITY: no generic agent `evaluate` is exposed —
  // `browserPerformAction` accepts fixed actions only (see README).

  /**
   * Open (create-if-absent) or navigate a conversation's view. `opts.force`
   * reloads on same URL; `opts.agent` marks model-issued nav, which the main
   * process gates behind a scheme/host allowlist (URL-bar nav omits it).
   * @param {string} conversationId
   * @param {string} url
   * @param {{x:number,y:number,width:number,height:number,devicePixelRatio?:number}} [bounds]
   * @param {{force?: boolean, agent?: boolean, sourceHostId?: string, sessionHostProtocol?: number, rememberedArcaHostId?: string}} [opts]
   */
  browserOpenOrNavigate: (conversationId, url, bounds, opts) =>
    ipcRenderer.invoke("omnigent:browser-open-or-navigate", { conversationId, url, bounds, opts }),
  /**
   * Attach a conversation's view to the host window (detaching the previous
   * active one). Pass null to detach everything (no pane mounted).
   * @param {string | null} conversationId
   */
  browserSetActive: (conversationId, options) =>
    ipcRenderer.invoke("omnigent:browser-set-active", {
      conversationId,
      focus: options?.focus === true,
    }),
  /** The attached browser page's view id if it has keyboard focus, else null. */
  browserFocusedView: () => ipcRenderer.invoke("omnigent:browser-focused-view"),
  /**
   * Hide (true) or show (false) the active browser view while a DOM overlay is
   * open, so the native layer doesn't cover dialogs/menus/tooltips/toasts.
   * @param {boolean} suppressed
   */
  browserSetSuppressed: (suppressed) =>
    ipcRenderer.invoke("omnigent:browser-set-suppressed", { suppressed }),
  /**
   * Reposition the conversation's view to freshly-measured placeholder bounds.
   * @param {string} conversationId
   * @param {{x:number,y:number,width:number,height:number,devicePixelRatio?:number}} bounds
   */
  browserResize: (conversationId, bounds) =>
    ipcRenderer.invoke("omnigent:browser-resize", { conversationId, bounds }),
  /**
   * Capture the conversation's view as a base64 PNG data URL.
   * @param {string} conversationId
   * @returns {Promise<{ ok: boolean, dataUrl?: string, error?: string }>}
   */
  browserScreenshot: (conversationId, opts) =>
    ipcRenderer.invoke("omnigent:browser-screenshot", {
      deadlineAt: opts?.deadlineAt,
      conversationId,
      opts,
    }),
  /** Perform a fixed snapshot, click or type action in the conversation's view. */
  browserPerformAction: (conversationId, action, params, opts) =>
    ipcRenderer.invoke("omnigent:browser-perform-action", { conversationId, action, params, opts }),
  // The agent browser tools' per-session tab records, kept in main (browserTabs.js).
  browserTabs: (args) => ipcRenderer.invoke("omnigent:browser-tabs", args),
  onBrowserTabsChanged: (callback) => {
    const listener = (_event, payload) => callback(payload);
    ipcRenderer.on("omnigent:browser-tabs-changed", listener);
    return () => ipcRenderer.removeListener("omnigent:browser-tabs-changed", listener);
  },
  /** @deprecated Until v0.21: main translates only recognized v0.18 action templates. */
  browserExecute: (conversationId, js, opts) =>
    ipcRenderer.invoke("omnigent:browser-execute", { conversationId, js, opts }),
  /**
   * Destroy the conversation's view (explicit close — unmount only detaches).
   * @param {string} conversationId
   * @param {string} [reason]
   */
  browserClose: (conversationId, reason, opts) =>
    ipcRenderer.invoke("omnigent:browser-close", {
      conversationId,
      reason,
      deadlineAt: opts?.deadlineAt,
      expectedNavs: opts?.expectedNavs,
    }), // deadlineAt, expectedNavs
  /**
   * Subscribe to which conversation's browser view is currently attached to the
   * host window (`{conversationId}` or `{conversationId: null}` when detached).
   * The registry fires this on every attach/detach. Returns an unsubscribe.
   * @param {(payload: { conversationId: string | null }) => void} callback
   * @returns {() => void}
   */
  onBrowserHostActiveChanged: (callback) => {
    const listener = (_event, payload) => callback(payload);
    ipcRenderer.on("browser-host-active-changed", listener);
    return () => ipcRenderer.removeListener("browser-host-active-changed", listener);
  },
  /**
   * Forward Ctrl+Tab, Control release, and Escape from the focused embedded
   * Browser WebContents so the shell's recent-session switcher can own them.
   * @param {(payload: Record<string, unknown>) => void} callback
   * @returns {() => void}
   */
  onBrowserRecentSessionInput: (callback) => {
    const listener = (_event, payload) => callback(payload);
    ipcRenderer.on("browser-recent-session-input", listener);
    return () => ipcRenderer.removeListener("browser-recent-session-input", listener);
  },
  /** Enable native Ctrl+Tab forwarding only while this renderer supports it. */
  browserSetRecentSessionSwitchSupported: (supported) =>
    ipcRenderer.invoke("omnigent:browser-set-recent-session-switch-supported", { supported }),
  /**
   * The app chords (physical modifiers plus `code` or `key`) a focused embedded
   * page should hand to this renderer; an empty list hands over none.
   * @param {{ key?: string, code?: string, metaKey: boolean, ctrlKey: boolean, altKey: boolean, shiftKey: boolean }[]} chords
   */
  browserSetForwardedChords: (chords) =>
    ipcRenderer.invoke("omnigent:browser-set-forwarded-chords", { chords }),
  /**
   * A forwarded app chord from a focused embedded page, as keydown fields.
   * @param {(payload: Record<string, unknown>) => void} callback
   * @returns {() => void}
   */
  onBrowserForwardedInput: (callback) => {
    const listener = (_event, payload) => callback(payload);
    ipcRenderer.on("browser-forwarded-input", listener);
    return () => ipcRenderer.removeListener("browser-forwarded-input", listener);
  },
  /**
   * Subscribe to page links Cmd/Ctrl- or middle-clicked in an embedded browser
   * view (`{conversationId, url}`, where conversationId is the clicked view's id).
   * @param {(payload: { conversationId: string, url: string }) => void} callback
   * @returns {() => void}
   */
  onBrowserOpenTab: (callback) => {
    const listener = (_event, payload) => callback(payload);
    ipcRenderer.on("browser-open-tab", listener);
    return () => ipcRenderer.removeListener("browser-open-tab", listener);
  },
  /** Route modifier-clicked page links to `onBrowserOpenTab` while supported. */
  browserSetOpenTabSupported: (supported) =>
    ipcRenderer.invoke("omnigent:browser-set-open-tab-supported", { supported }),
  /** Clear the native Ctrl+Tab latch when the renderer has no sessions to show. */
  browserCancelRecentSessionSwitch: () =>
    ipcRenderer.invoke("omnigent:browser-cancel-recent-session-switch"),
  /**
   * Subscribe to browser-view creation (`{conversationId}`), fired the first
   * time a view is created — including detached (fresh conversation), which is
   * how the SPA learns to mount+attach it. Returns an unsubscribe.
   * @param {(payload: { conversationId: string }) => void} callback
   * @returns {() => void}
   */
  onBrowserViewCreated: (callback) => {
    const listener = (_event, payload) => callback(payload);
    ipcRenderer.on("browser-view-created", listener);
    return () => ipcRenderer.removeListener("browser-view-created", listener);
  },
  /**
   * Whether a view already exists for a conversation — lets a re-mounting pane
   * re-attach it without waiting for a fresh create event.
   * @param {string} conversationId
   * @returns {Promise<{ exists: boolean, url?: string, pendingUrl?: string, title?: string, canGoBack?: boolean, canGoForward?: boolean }>}
   */
  browserHasView: (conversationId) =>
    ipcRenderer.invoke("omnigent:browser-has-view", { conversationId }),
  /**
   * Subscribe to browser-view close events (`{conversationId, reason}`) so the
   * SPA can drop the pane when the view is destroyed. Returns an unsubscribe.
   * @param {(payload: { conversationId: string, reason: string | null }) => void} callback
   * @returns {() => void}
   */
  onBrowserViewClosed: (callback) => {
    const listener = (_event, payload) => callback(payload);
    ipcRenderer.on("browser-view-closed", listener);
    return () => ipcRenderer.removeListener("browser-view-closed", listener);
  },

  // ── Toolbar: history navigation + reload ───────────────────────────────
  // Drive the conversation's view through its own history. Each resolves
  // `{ ok, canGoBack?, canGoForward?, error? }` so the toolbar can refresh its
  // disabled-button state without waiting for the browser-nav-state event.

  /**
   * Navigate the conversation's view back one history entry (no-op if it can't).
   * @param {string} conversationId
   * @returns {Promise<{ ok: boolean, canGoBack?: boolean, canGoForward?: boolean, error?: string }>}
   */
  browserGoBack: (conversationId) =>
    ipcRenderer.invoke("omnigent:browser-go-back", { conversationId }),
  /**
   * Navigate the conversation's view forward one history entry.
   * @param {string} conversationId
   * @returns {Promise<{ ok: boolean, canGoBack?: boolean, canGoForward?: boolean, error?: string }>}
   */
  browserGoForward: (conversationId) =>
    ipcRenderer.invoke("omnigent:browser-go-forward", { conversationId }),
  /**
   * Reload the conversation's view.
   * @param {string} conversationId
   * @returns {Promise<{ ok: boolean, error?: string }>}
   */
  browserReload: (conversationId) =>
    ipcRenderer.invoke("omnigent:browser-reload", { conversationId }),
  /**
   * Toggle Chrome DevTools (docked bottom) for the conversation's view.
   * @param {string} conversationId
   * @returns {Promise<{ ok: boolean, error?: string }>}
   */
  openBrowserDevTools: (conversationId) =>
    ipcRenderer.invoke("omnigent:open-browser-devtools", { conversationId }),
  /**
   * Inspect the user's local Google Chrome profiles for cookies: in the site
   * tree the conversation's view is currently on (`profiles`), and across every
   * website (`allSitesProfiles`). Metadata only (profile name + counts): no
   * Keychain access and no cookie values. macOS only.
   * @param {string} conversationId
   * @returns {Promise<{ ok: boolean, host?: string, scopes?: string[], profiles?: Array<{ id: string, name: string, cookieCount: number, scopes?: Array<{ host: string, cookieCount: number }> }>, allSitesProfiles?: Array<{ id: string, name: string, cookieCount: number }>, error?: string }>}
   */
  browserChromeCookiePreview: (conversationId) =>
    ipcRenderer.invoke("omnigent:browser-chrome-cookie-preview", { conversationId }),
  /**
   * Copy one Chrome profile's cookies into the conversation's own (in-memory)
   * session. Decrypts via the Keychain, so the first import shows a system
   * approval prompt.
   * @param {string} conversationId
   * `scope` is `"*"` for every website, or the site tree to copy (the page's
   * host or a parent domain); main rejects a site that isn't an ancestor of the
   * page, and `expectedHost` must then still match the view's site.
   * @param {{ profileId: string, expectedHost: string, scope?: string }} args
   * @returns {Promise<{ ok: boolean, imported?: number, skipped?: number, failed?: number, error?: string }>}
   */
  browserChromeCookieImport: (conversationId, args) =>
    ipcRenderer.invoke("omnigent:browser-chrome-cookie-import", {
      conversationId,
      profileId: args?.profileId,
      expectedHost: args?.expectedHost,
      scope: args?.scope,
    }),
  /**
   * Subscribe to URL and title changes, including background views, so the
   * address bar and tab labels stay current. Returns an unsubscribe.
   * @param {(payload: { conversationId: string, url: string, title?: string }) => void} callback
   * @returns {() => void}
   */
  onBrowserUrlChanged: (callback) => {
    const listener = (_event, payload) => callback(payload);
    ipcRenderer.on("browser-url-changed", listener);
    return () => ipcRenderer.removeListener("browser-url-changed", listener);
  },
  /**
   * Subscribe to back/forward availability for a conversation's view, pushed
   * whenever it navigates. Lets the toolbar enable/disable the arrows.
   * @param {(payload: { conversationId: string, canGoBack: boolean, canGoForward: boolean }) => void} callback
   * @returns {() => void}
   */
  onBrowserNavState: (callback) => {
    const listener = (_event, payload) => callback(payload);
    ipcRenderer.on("browser-nav-state", listener);
    return () => ipcRenderer.removeListener("browser-nav-state", listener);
  },

  ...designTools,

  // ── Design mode (point-and-prompt) ─────────────────────────────────────
  // Toggle the in-page picker + popup. On Send, the SPA gets the submit via
  // onBrowserElementPromptSubmit, routes it as a normal chat message (no backend
  // route), then calls browserSignalDesignResult to paint the popup. Electron-only.

  /**
   * Inject the design-mode picker into the conversation's view.
   * @param {string} conversationId
   * @returns {Promise<{ ok: boolean, error?: string }>}
   */
  browserEnableDesignMode: (conversationId) =>
    ipcRenderer.invoke("omnigent:browser-enable-design-mode", { conversationId }),
  /**
   * Tear the design-mode picker back down.
   * @param {string} conversationId
   * @returns {Promise<{ ok: boolean, error?: string }>}
   */
  browserDisableDesignMode: (conversationId) =>
    ipcRenderer.invoke("omnigent:browser-disable-design-mode", { conversationId }),
  /**
   * Signal a submit's success/failure back into the in-page popup so it shows
   * green/red feedback. `id` must match the submitId the popup emitted.
   * @param {string} conversationId
   * @param {{ id: number, ok: boolean, message?: string }} result
   * @returns {Promise<{ ok: boolean, error?: string }>}
   */
  browserSignalDesignResult: (conversationId, result) =>
    ipcRenderer.invoke("omnigent:browser-signal-design-result", {
      conversationId,
      id: result?.id,
      ok: result?.ok,
      message: result?.message,
    }),
  /**
   * Subscribe to element-selection events. Payload: element info + a cropped
   * base64 screenshot (`{conversationId, ...info, screenshot}`). Returns an unsubscribe.
   * @param {(payload: Record<string, unknown>) => void} callback
   * @returns {() => void}
   */
  onBrowserElementSelected: (callback) => {
    const listener = (_event, payload) => callback(payload);
    ipcRenderer.on("browser-element-selected", listener);
    return () => ipcRenderer.removeListener("browser-element-selected", listener);
  },
  /**
   * Subscribe to element-prompt submits (Send/Enter). Payload:
   * `{conversationId, id, element, prompt}`. Returns an unsubscribe.
   * @param {(payload: Record<string, unknown>) => void} callback
   * @returns {() => void}
   */
  onBrowserElementPromptSubmit: (callback) => {
    const listener = (_event, payload) => callback(payload);
    ipcRenderer.on("browser-element-prompt-submit", listener);
    return () => ipcRenderer.removeListener("browser-element-prompt-submit", listener);
  },
  /**
   * Subscribe to element-prompt dismissals (user pressed × / Escape).
   * Payload: `{conversationId}`. Returns an unsubscribe.
   * @param {(payload: { conversationId: string }) => void} callback
   * @returns {() => void}
   */
  onBrowserElementPromptDismiss: (callback) => {
    const listener = (_event, payload) => callback(payload);
    ipcRenderer.on("browser-element-prompt-dismiss", listener);
    return () => ipcRenderer.removeListener("browser-element-prompt-dismiss", listener);
  },
});

// Setup-page bridge: persist + navigate to a server URL, and read the saved
// one to pre-fill the form. Separate object so the SPA never sees it.
contextBridge.exposeInMainWorld("omnigentSetup", {
  getServerUrl: () => ipcRenderer.invoke("omnigent:get-server-url"),
  /**
   * Persist + navigate to a server URL. Connecting this machine as a runner is
   * a separate, explicit action from the host menu — not a connect-time choice.
   * @param {string} url
   * @param {{requestId?: string}} [opts]
   */
  setServerUrl: (url, opts) => ipcRenderer.invoke("omnigent:set-server-url", url, opts),
  /** Cancel only this setup window's matching connection attempt. */
  cancelServerConnection: (requestId) =>
    ipcRenderer.invoke("omnigent:cancel-server-connection", requestId),
  /** Subscribe to connecting/authenticating phases for a request ID. */
  onConnectionProgress: (callback) => {
    const listener = (_event, progress) => callback(progress);
    ipcRenderer.on("omnigent:connection-progress", listener);
    return () => ipcRenderer.removeListener("omnigent:connection-progress", listener);
  },
  /** Organization-provided server URLs from macOS Managed Preferences. */
  getManagedServers: () => ipcRenderer.invoke("omnigent:get-managed-servers"),
  /** Display names for those servers, server URL → name. */
  getManagedServerNames: () => ipcRenderer.invoke("omnigent:get-managed-server-names"),
  /** Names servers gave themselves in their manifest, origin → name (display only). */
  getServerNames: () => ipcRenderer.invoke("omnigent:get-server-names"),
  /** Wizard capabilities, e.g. `{v2Forced}` — v2Forced disables "Switch to
   *  legacy" because the env var pins the selector on. */
  getSetupCapabilities: () => ipcRenderer.invoke("omnigent:get-setup-capabilities"),
  /** Runners the onboarding runner step offers for `url`: `{remote, bundledCli}`.
   *  @param {string} url */
  getRunnerOptions: (url) => ipcRenderer.invoke("omnigent:get-runner-options", url),
  /** Connect the onboarding runner ("local" | "remote") to `url`. Resolves
   *  `{ok, error?}`; output streams via onRunnerConnectLog.
   *  @param {string} url @param {"local"|"remote"} runner */
  connectRunner: (url, runner) => ipcRenderer.invoke("omnigent:connect-runner", url, runner),
  /** Stop the in-flight connectRunner sign-in. Resolves whether one was running. */
  cancelRunnerConnect: () => ipcRenderer.invoke("omnigent:cancel-runner-connect"),
  /** Subscribe to connectRunner output. Returns an unsubscribe function.
   *  @param {(line: string) => void} callback */
  onRunnerConnectLog: (callback) => {
    const listener = (_event, payload) => callback(payload?.line ?? "");
    ipcRenderer.on("omnigent:runner-connect-log", listener);
    return () => ipcRenderer.removeListener("omnigent:runner-connect-log", listener);
  },
  /** Live color-scheme override for the wizard (System/Light/Dark). Not
   *  persisted — resets to the OS default on relaunch.
   *  @param {"light"|"dark"|"system"} scheme */
  setColorScheme: (scheme) => ipcRenderer.send("omnigent:setup-set-color-scheme", scheme),
  /** Current color scheme: `{source, effective}` — the persisted-for-the-session
   *  source (system/light/dark) and the resolved appearance. Seeds the wizard's
   *  radio + `.dark` class on load (themeSource may hold a value set earlier). */
  getColorScheme: () => ipcRenderer.invoke("omnigent:setup-get-color-scheme"),
  /** Subscribe to the wizard's effective theme ("dark"/"light") so the renderer
   *  can sync its `.dark` class; fires on set and on OS changes. */
  onColorScheme: (callback) => {
    const listener = (_event, theme) => callback(theme);
    ipcRenderer.on("omnigent:setup-theme", listener);
    return () => ipcRenderer.removeListener("omnigent:setup-theme", listener);
  },
  /** Recently-connected server URLs, most recent first. */
  getRecentServers: () => ipcRenderer.invoke("omnigent:get-recent-servers"),
  /** Drop one recent server from the saved list; resolves the remaining ones. */
  forgetRecentServer: (url) => ipcRenderer.invoke("omnigent:forget-recent-server", url),
  /**
   * Advisory reachability probe for a server URL; resolves
   * `{status: "ok" | "reachable" | "unreachable"}`. Never gates connecting.
   * @param {string} url
   */
  checkServer: (url) => ipcRenderer.invoke("omnigent:check-server", url),
  /** Copy text from the bundled setup page to the native clipboard. */
  copyText: (text) => ipcRenderer.invoke("omnigent:copy-setup-text", text),
  /**
   * Toggle the revamped server selector and reload this window to the chosen
   * setup page. `true` → new experience, `false` → classic. No-op if the env
   * var forces the choice.
   * @param {boolean} enabled
   */
  setServerSelectorV2: (enabled) => ipcRenderer.invoke("omnigent:set-server-selector-v2", enabled),
  /**
   * Whether the `omnigent` CLI is installed/runnable, e.g.
   * `{installed, path, version, source, installCommand}`.
   */
  getCliStatus: () => ipcRenderer.invoke("omnigent:get-cli-status"),
  /**
   * Set an explicit path to the omnigent binary. Resolves the CLI status plus
   * `accepted` (whether that exact path validated and was saved).
   * @param {string} path
   */
  setCliPath: (path) => ipcRenderer.invoke("omnigent:set-cli-path", path),
  /** Native file picker for the omnigent binary; resolves the path or null. */
  browseCliPath: () => ipcRenderer.invoke("omnigent:browse-cli-path"),
  /**
   * Start (or reuse) the local server. Resolves `{ok, url?, error?}`; the
   * caller then connects to `url` via setServerUrl.
   */
  startLocalServer: () => ipcRenderer.invoke("omnigent:start-local-server"),
  /**
   * Subscribe to the local server's startup log lines (streamed while it boots
   * during startLocalServer). Returns an unsubscribe function. Absent on older
   * shells → the setup page falls back to phase-only display.
   * @param {(line: string) => void} callback
   */
  onLocalServerSetupLog: (callback) => {
    const listener = (_event, payload) => callback(payload?.line ?? "");
    ipcRenderer.on("omnigent:local-server-setup-log", listener);
    return () => ipcRenderer.removeListener("omnigent:local-server-setup-log", listener);
  },
  /**
   * Install the omnigent CLI (macOS). Resolves `{ok, error?, installed}` once
   * the installer finishes; output streams via onCliInstallLog.
   */
  installCli: () => ipcRenderer.invoke("omnigent:cli-install"),
  /**
   * Subscribe to the CLI installer's output lines. Returns an unsubscribe fn.
   * @param {(line: string) => void} callback
   */
  onCliInstallLog: (callback) => {
    const listener = (_event, payload) => callback(payload?.line ?? "");
    ipcRenderer.on("omnigent:cli-install-log", listener);
    return () => ipcRenderer.removeListener("omnigent:cli-install-log", listener);
  },
});

// Electron draws no WebAuthn UI, so the shell shows a notice while a sign-in page waits
// for a security key; Windows draws its own dialog. Sandboxed preloads can't require the
// observer, so it is copied from browser_view_preload.js (a test keeps them identical).
if (process.platform !== "win32") {
  contextBridge.executeInMainWorld({
    func: observeWebAuthnRequests,
    args: [(pending) => ipcRenderer.send("omnigent:browser-webauthn-pending", pending === true)],
  });
}

function observeWebAuthnRequests(report) {
  const prototype = globalThis.CredentialsContainer?.prototype;
  if (!prototype) return;
  const apply = Reflect.apply;
  const then = Promise.prototype.then;
  const describe = Object.getOwnPropertyDescriptor;
  const prototypeOf = Object.getPrototypeOf;
  const hasOwn = Object.hasOwn;
  let pending = 0;
  const safeReport = (value) => {
    try {
      report(value);
    } catch {
      // Keep the observer's own errors, e.g. during unload, out of the page.
    }
  };
  const settle = () => {
    pending -= 1;
    if (pending === 0) safeReport(false);
  };
  for (const name of ["get", "create"]) {
    const descriptor = Object.getOwnPropertyDescriptor(prototype, name);
    if (typeof descriptor?.value !== "function") continue;
    // A Proxy keeps name and length; toString stays native but drops the name.
    descriptor.value = new Proxy(descriptor.value, {
      apply(target, thisArg, args) {
        let prompted = false;
        try {
          // Skip accessor options so their getters run only in the native call.
          // Inspecting inherited descriptors can still invoke a Proxy's traps.
          const member = (key) => {
            for (let source = args[0]; source != null; source = prototypeOf(source)) {
              const property = describe(source, key);
              if (!property) continue;
              if (!hasOwn(property, "value")) throw new TypeError("accessor option");
              return property.value;
            }
            return undefined;
          };
          const mediation = member("mediation");
          // Autofill (conditional), silent and immediate mediation show no browser prompt.
          prompted =
            Boolean(member("publicKey")) &&
            (mediation === undefined || mediation === "optional" || mediation === "required");
        } catch {
          // Unreadable options are left to the native call.
        }
        const result = apply(target, thisArg, args);
        if (prompted) {
          try {
            // `then` consults the page-controlled Promise species, so it may throw. Observing
            // the promise also marks a rejection handled, which only affects unhandledrejection.
            apply(then, result, [settle, settle]);
            pending += 1;
            safeReport(true);
          } catch {
            // An unobservable request must not leave the notice up.
          }
        }
        return result;
      },
    });
    Object.defineProperty(prototype, name, descriptor);
  }
}
