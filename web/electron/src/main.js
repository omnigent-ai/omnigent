// Omnigent desktop shell — Electron edition.
//
// A deliberately thin Electron wrapper around the existing web UI. It bundles
// small shell-owned surfaces (setup, About, update notices); the real
// application UI is the SPA served by the Omnigent server itself. At startup we read a persisted
// server URL and, if present, load it directly so the user lands in the same
// UI they'd see in a browser — now with OS-native notifications and a
// dock/taskbar badge (wired up on the web side via `src/lib/nativeBridge.ts`,
// which detects the Electron preload on `window.omnigentDesktop`).
//
// The "load the server's own SPA" model means there is ZERO UI duplication
// here: change the web app and the desktop app changes with it on next launch.

"use strict";

const {
  app,
  BrowserWindow,
  WebContentsView,
  Menu,
  Notification,
  clipboard,
  dialog,
  globalShortcut,
  ipcMain,
  MessageChannelMain,
  nativeImage,
  nativeTheme,
  net,
  powerMonitor,
  screen,
  session,
  shell,
  systemPreferences,
} = require("electron");
const { autoUpdater } = require("electron-updater");
const { createDesktopUpdater } = require("./desktop_updater");
const { createUpdateOverlay } = require("./update_overlay");
const { createConnectionLoading } = require("./connection_loading");
const { createAboutWindow, resolveAppIconDataUrl } = require("./about_window");
const { registerFileReveal } = require("./fileReveal");
const { registerFolderChooser } = require("./folderChooser");
const { registerTerminalLocalPaths } = require("./terminalLocalPaths");
const { readFindSeed } = require("./findSeed");
const fs = require("node:fs");
const path = require("node:path");
const { pathToFileURL } = require("node:url");
const { omnigentBuild } = require("../package.json");
const { execFile } = require("node:child_process");
const { registerLocalhostCors } = require("./localhost_cors");
const {
  createCustomRequestHeadersHook,
  savedCustomRequestHeaders,
} = require("./custom_request_headers");
const { createCustomRequestHeadersWindow } = require("./custom_request_headers_window");
const { isLoopbackPreviewUrl } = require("./browserUrlPolicy");
const {
  registerBrowserPermissions,
  createBrowserPermissionStore,
} = require("./browserPermissions");
const { createBrowserPermissionPrompt } = require("./browserPermissionPrompt");
const { attachSecurityKeyNotice } = require("./browserSecurityKeyNotice");
const {
  normalizeUrl,
  normalizeRecentServers,
  expandDatabricksWorkspaceUrl,
  normalizeSavedServerUrl,
  fetchServerManifest,
  isDatabricksManagedServerUrl,
  isDatabricksOAuthServerUrl,
  isLoopbackServerUrl,
  databricksWorkspaceUiUrl,
  PRE_MANIFEST_BASELINE,
  parseManifestAuth,
  sanitizeServerName,
} = require("./url");
const { parseOmnigentDeepLink, chooseDeepLinkStrategy, acceptCliDeepLink } = require("./deepLink");
const { startDesktopOpenServer } = require("./desktopOpenServer");
const {
  createDatabricksHostIdentities,
  connectedWorkspacesBehind,
  pageWorkspaceId,
} = require("./databricksFrontDoor");
const {
  parseServerLabels,
  serverLabel,
  labeledWorkspace,
  withConnectLabel,
} = require("./server_labels");
const { registerWorkspaceChromeHide } = require("./workspace-chrome");
const { registerWorkspaceRootBounce } = require("./workspace-root-bounce");
const { registerServerAwayWatch, AWAY_BANNER_DELAY_MS } = require("./away_banner");
const { createReturnBanner } = require("./return_banner");
const { createReconnectOverlay } = require("./reconnect_overlay");
const {
  currentBrowserPage,
  nativeBrowserPreviewEnabled,
  nativeBrowserTabsEnabled,
  paneResources,
  openNativeBrowserWindow,
} = require("./nativeBrowserWindow");
const { createNativePaneBackend } = require("./nativeBrowserPane");
const { createBrowserViewRegistry } = require("./browserViewRegistry");
const { registerBrowserTabsIpc } = require("./browserTabs");
const { createBrowserViewBoundsController } = require("./browserViewBounds");
const { routeFindShortcut, pageFindScript } = require("./findShortcut");
const { goBack, goForward, registerBrowserIpc } = require("./browserIpc");
const { createMacChromeHost } = require("./macChromeHost");
const { macChromeConsentDialog } = require("./macChromeConsent");
const { registerMacChromeAgentIpc } = require("./macChromeAgentIpc");
const { registerMacChromeViewerIpc } = require("./macChromeViewerIpc");

// The desktop's own Chrome on the Mac, for agents of the user's sessions (macChromeHost.js).
let macChromeHost = null;
const { isBrowserViewFocused, sharedDesignTools } = require("./designTools");
const {
  addTrustedRemoteHost,
  isTrustedRemoteContext,
  readTrustedRemoteHosts,
  removeTrustedRemoteHost,
  serializeTrustedRemoteHosts,
  normalizeTrustedHostId,
} = require("./trustedRemoteHosts");
const { createTrustedRemoteHostRequests } = require("./trustedRemoteHostRequests");
const { normalizedServerTarget } = require("./hostStatusIdentity");
const { arcaTarget, createArcaIdentityStore, isArcaAgentContext } = require("./arcaIdentity");
const {
  createHostThisMachineChecker,
  createOmnigentPortsReader,
  createOwnAddressesReader,
  isHostThisMachine: isHostThisMachineNow,
  SESSION_HOST_PROTOCOL,
  SSH_PREVIEW_PROTOCOL,
  TRUSTED_REMOTE_PREVIEW_PROTOCOL,
} = require("./hostIdentity");
const { isDeveloperModeEnabled } = require("./developer_mode");
const { DEV_DOMAIN, getDevUserDefault } = require("./dev_preferences");
const {
  excludingManagedServers,
  getDatabricksInternalFeaturesEnabled,
  getManagedServerNames,
  getManagedServerUrls,
} = require("./managed_preferences");
const arca = require("./arca");
const arcaOnboarding = require("./arca_onboarding");
const cliInstall = require("./cli_install");
const isaac = require("./isaac");
const { createArcaConnectFlow } = require("./arca_connect_window");
const { createArcaAutoConnect } = require("./arca_autoconnect");
const sshConnect = require("./ssh_connect");
const { createSshConnectFlow } = require("./ssh_connect_window");
const { registerSessionExpiryReload } = require("./session-expiry");
const { ensureDatabricksSession } = require("./databricks-session");
const {
  deleteStoredToken: forgetDatabricksToken,
  expireStoredAccessToken,
  removeStoredRefreshToken,
  whenRefreshSettled: whenDatabricksRefreshSettled,
} = require("./databricks-oauth");
const oidcCredentials = require("./oidc-credentials");
const { createOidcAuth } = require("./oidc-auth");
const {
  readDatabricksAuthMode,
  usesDatabricksBrowserAuth,
  isDatabricksLoginUrl,
  createDatabricksAuth,
  isTransientRenewalError,
  SESSION_REJECTED,
  IP_ACL_BLOCKED,
} = require("./databricks-auth");
const { decideWindowOpen, stripCrossOriginOpenerHeaders, WEB_SCHEMES } = require("./popupPolicy");
const {
  SETTINGS_PATH,
  focusedConnectedWindow,
  aboutMenuItem,
  macApplicationMenu,
  settingsMenuItem,
} = require("./settingsNavigation");
const { createQuitConfirmation } = require("./quitConfirmation");
const { createRightSidebarWindow } = require("./rightSidebarWindow");
const { acceleratorLabel, createGlobalShortcuts } = require("./globalShowShortcut");
const {
  FLOATING_COMPOSER_PATH,
  FRAME_SETTINGS_KEY,
  FLOATING_COMPOSER_PRELOAD_DELAY_MS,
  createFloatingComposerController,
  createFloatingComposerPreloader,
  fadeInFloatingComposer,
  floatingComposerAppPagePath,
  floatingComposerLaunchNote,
  floatingComposerSessionPath,
  floatingComposerWindowOptions,
} = require("./floating_composer_window");
const { createFloatingLaunchNotes } = require("./floating_launch_notes");
const {
  createFloatingComposerSupport,
  floatingComposerTarget,
  mainWindowsByRecency,
  serverPageOf,
} = require("./floating_composer_support");
const {
  menuStateChanged,
  registerDesktopCommandStateReset,
  registerPickListMenuYield,
  sanitizeDesktopCommandState,
} = require("./desktopCommands");
const {
  SESSION_WINDOW_SIZE,
  findSessionWindow,
  sessionWindowPath,
  withoutSessionWindowQuery,
} = require("./sessionWindows");
const omnigentCli = require("./omnigent_cli");
const { workspaceSocketRequest } = require("./workspaceSocket");
const { createWorkspaceSshForwards } = require("./workspaceSshForwards");
const { createSshHostStore } = require("./sshHosts");
const { createSshTargetChecks } = require("./sshTargets");
const { createSshPreviewHosts } = require("./sshPreviewHosts");
const { verifySshPreviewIdentity } = require("./sshPreviewIdentity");

const serverManager = require("./server_manager");
const { diagnostics } = require("./diagnostics");

const isHostThisMachine = createHostThisMachineChecker();

/** Absolute path to the bundled setup page (the "connect to server" form). */
const SETUP_PAGE = path.join(__dirname, "..", "setup", "index.html");

/** Shell-owned About page opened from the application menu. */
const ABOUT_PAGE = path.join(__dirname, "..", "about", "index.html");

/** Shell-owned editor for the Debug menu's custom request headers. */
const CUSTOM_REQUEST_HEADERS_PAGE = path.join(__dirname, "..", "custom-headers", "index.html");

/** The setup page's file:// URL, for verifying IPC sender frames. */
const SETUP_PAGE_URL = pathToFileURL(SETUP_PAGE);

/** React server selector (built by web's `build:server-selector-v2`). */
const SERVER_SELECTOR_V2_PAGE = path.join(
  __dirname,
  "..",
  "server-selector-v2",
  "server-selector-v2.html",
);
const SERVER_SELECTOR_V2_PAGE_URL = pathToFileURL(SERVER_SELECTOR_V2_PAGE);

/** True when OMNIGENT_SERVER_SELECTOR_V2 forces the wizard on (CI/dev override). */
function serverSelectorV2EnvForced() {
  return process.env.OMNIGENT_SERVER_SELECTOR_V2 === "1";
}

/** V2 defaults on for macOS users. */
function serverSelectorV2Enabled() {
  // If enforced by the environment variable, enable.
  if (serverSelectorV2EnvForced()) {
    return true;
  }
  const savedPreference = loadSettings().server_selector_v2 ?? null;

  // Respect the user's preference.
  if (savedPreference !== null) {
    return savedPreference === true;
  }

  // Enable on macOS only.
  return process.platform === "darwin";
}

/** Which setup page to load — the server selector when enabled. */
function setupPagePath() {
  return serverSelectorV2Enabled() ? SERVER_SELECTOR_V2_PAGE : SETUP_PAGE;
}

/**
 * The wizard's Vite dev-server URL, used only in an unpackaged build with the
 * wizard enabled. Defaults to the fixed port the `dev:server-selector-v2` script
 * pins (see web/vite.server-selector-v2.config.ts);
 * OMNIGENT_SERVER_SELECTOR_V2_DEV_URL overrides it. Null when not applicable, so
 * a packaged build always loads the file://.
 */
function serverSelectorV2DevUrl() {
  if (app.isPackaged || !serverSelectorV2Enabled()) return null;
  return (
    process.env.OMNIGENT_SERVER_SELECTOR_V2_DEV_URL ||
    "http://localhost:5174/server-selector-v2.html"
  );
}

/**
 * Dev-only onboarding mock, driven by env vars so the wizard's four desktop
 * variants can be exercised in the real Electron shell without managed
 * preferences or a real server. Translates OMNIGENT_ONBOARDING_MOCK* into the `?mock=1&…` query the
 * renderer's mockSetup.ts reads. Empty (no query) unless the mock is on, and
 * never active in a packaged build. See web/src/pages/onboarding/mockSetup.ts.
 *
 *   OMNIGENT_ONBOARDING_MOCK=1                 enable
 *   OMNIGENT_ONBOARDING_MOCK_MANAGED=url,url   managed preset servers
 *   OMNIGENT_ONBOARDING_MOCK_RECENTS=url,url   recent servers
 *   OMNIGENT_ONBOARDING_MOCK_INSTALLED=1       returning user
 *   OMNIGENT_ONBOARDING_MOCK_REMOTE_ENV=1      offer the remote environment
 *
 * @returns {string} A query string without the leading "?", or "".
 */
function onboardingMockSearch() {
  if (app.isPackaged || process.env.OMNIGENT_ONBOARDING_MOCK !== "1") return "";
  const p = new URLSearchParams({ mock: "1" });
  if (process.env.OMNIGENT_ONBOARDING_MOCK_MANAGED)
    p.set("managed", process.env.OMNIGENT_ONBOARDING_MOCK_MANAGED);
  if (process.env.OMNIGENT_ONBOARDING_MOCK_RECENTS)
    p.set("recents", process.env.OMNIGENT_ONBOARDING_MOCK_RECENTS);
  if (process.env.OMNIGENT_ONBOARDING_MOCK_INSTALLED === "1") p.set("installed", "1");
  if (process.env.OMNIGENT_ONBOARDING_MOCK_REMOTE_ENV === "1") p.set("remote", "1");
  return p.toString();
}

/**
 * Load the setup page (or server selector) into `win`, appending `search`
 * (a query string without the leading "?", or empty).
 *
 * In dev with the wizard flag on, try the Vite dev server over http (so the
 * wizard gets HMR — it still runs in this window, keeping the omnigentSetup
 * bridge). If that server isn't running, loadURL rejects and we fall back to
 * the bundled file:// page. Prod always loads file://. Returns the load promise.
 *
 * Deferred to the next tick: this is often called from inside a `did-fail-load`
 * handler (a dead saved server bouncing back to setup). Navigating a webContents
 * synchronously while the failed load is still tearing down is unreliable —
 * Electron can drop the new navigation and strand the window on the error page
 * (seen in dev when BOTH the server and the Vite dev server are down). Letting
 * the failing load settle first makes the fallback land every time.
 */
function loadSetupPage(win, search = "") {
  cancelReconnect(win);
  abortConnectionAttempt(win);
  // Fold in the dev-only onboarding mock (env-driven); caller params win on
  // conflict. No-op in packaged builds / when the mock is off.
  const mock = onboardingMockSearch();
  let effectiveSearch = search;
  if (mock) {
    const merged = new URLSearchParams(mock);
    for (const [k, v] of new URLSearchParams(search)) merged.set(k, v);
    effectiveSearch = merged.toString();
  }
  const loadFile = () =>
    win.loadFile(setupPagePath(), effectiveSearch ? { search: effectiveSearch } : undefined);
  const devUrl = serverSelectorV2DevUrl();
  const run = () => {
    if (win.isDestroyed()) return Promise.resolve();
    // A panel never shows setup: it closes, and the next open builds it again.
    if (windows.has(win) && !isMainWindow(win)) {
      win.destroy();
      return Promise.resolve();
    }
    if (devUrl)
      return win.loadURL(effectiveSearch ? `${devUrl}?${effectiveSearch}` : devUrl).catch(loadFile);
    return loadFile();
  };
  return new Promise((resolve) => {
    setTimeout(() => resolve(run()), 0);
  });
}

/** Absolute path to the bundled find-in-page bar page. */
const FIND_PAGE = path.join(__dirname, "..", "find", "index.html");
// Built by web's `build:overlay` into electron/overlay/ (shipped by
// electron-builder). Shell-owned so the update UI is independent of the
// connected server's web-bundle version.
const UPDATE_OVERLAY_PAGE = path.join(__dirname, "..", "overlay", "update-overlay.html");

/** The find bar's file:// URL, for verifying IPC sender frames. */
const FIND_PAGE_URL = pathToFileURL(FIND_PAGE);

/** Find bar dimensions and inset from the parent's top-right corner. */
const FIND_BAR_WIDTH = 320;
const FIND_BAR_HEIGHT = 44;
const FIND_BAR_INSET = 16;

/**
 * Chromium net error for a cancelled/superseded navigation (ERR_ABORTED) —
 * fired by e.g. SPA redirects or a second loadURL, not a real failure.
 * Electron doesn't export the net error codes as named constants.
 */
const ERR_ABORTED = -3;
const ERR_TIMED_OUT = -7;
const ERR_BLOCKED_BY_CLIENT = -20;

/**
 * No-op preload for OAuth popup windows — children must never inherit the
 * shell preload's IPC bridges. See popup_preload.js.
 */
const POPUP_PRELOAD = path.join(__dirname, "popup_preload.js");

/** Reports embedded-browser WebAuthn requests; Windows draws its own WebAuthn dialog. */
const BROWSER_VIEW_PRELOAD =
  process.platform === "win32" ? undefined : path.join(__dirname, "browser_view_preload.js");

/** Absolute path to the app icon (PNG works for the macOS dock at runtime). */
const ICON_PNG = path.join(__dirname, "..", "icons", "icon.png");

const isDevBuild = !app.isPackaged || omnigentBuild === "dev";
const nativeBrowserPreview = nativeBrowserPreviewEnabled({
  packaged: app.isPackaged,
  platform: process.platform,
  systemVersion: process.platform === "darwin" ? process.getSystemVersion() : "",
  requested: app.commandLine.hasSwitch("owl-browser"),
});
const owlResources = paneResources(app.isPackaged, process.resourcesPath);
const nativeBrowserTabs = nativeBrowserTabsEnabled({
  resources: owlResources,
  platform: process.platform,
  systemVersion: process.platform === "darwin" ? process.getSystemVersion() : "",
  requested: app.commandLine.hasSwitch("owl-browser-tabs"),
});
const getUserDefault =
  !app.isPackaged && process.platform === "darwin"
    ? getDevUserDefault
    : systemPreferences.getUserDefault?.bind(systemPreferences);

/** Packaged builds require an explicit user default to enable debugging. */
function developerModeEnabled() {
  return isDeveloperModeEnabled({
    isPackaged: app.isPackaged,
    platform: process.platform,
    getUserDefault,
  });
}

/**
 * @param {number} count Active custom request headers.
 * @returns {string}
 */
function customRequestHeadersMenuLabel(count) {
  return count > 0 ? `Custom Request Headers (${count} active)…` : "Custom Request Headers…";
}

/** Read the current managed server list from macOS without persisting it. */
function managedServerUrls() {
  return getManagedServerUrls({ platform: process.platform, getUserDefault });
}

/** Display names for managed servers, keyed by server URL. */
function managedServerNames() {
  return getManagedServerNames({ platform: process.platform, getUserDefault });
}

/**
 * Whether the managed features flag is set. Read from macOS on
 * every call (never persisted), so profile changes apply live.
 */
function databricksInternalFeaturesEnabled() {
  return getDatabricksInternalFeaturesEnabled({ platform: process.platform, getUserDefault });
}

/**
 * The Arca connect console: a modal owned by the shell that asks consent by
 * showing the exact command, then streams its live output. A repeat connect
 * while one is in flight re-focuses the console and shares its outcome.
 */
const arcaIdentities = createArcaIdentityStore();
// Hosts this desktop connected over SSH, and the connections that reach their workspace sockets.
const onSshDestinationChanged = (serverUrl, hostId) =>
  sshPreviewHosts.destinationChanged(serverUrl, hostId);
const sshHosts = createSshHostStore(() => path.join(app.getPath("userData"), "ssh-hosts.json"), {
  onChange: onSshDestinationChanged,
});
const workspaceSshForwards = createWorkspaceSshForwards();
// Servers the user let read session files over SSH, saved in settings.json.
const sshFileAccessServers = (settings) =>
  Array.isArray(settings.ssh_file_access_servers) ? settings.ssh_file_access_servers : [];
const sshTargetChecks = createSshTargetChecks({
  record: sshHosts.record,
  isServerAllowed: (serverUrl) => {
    try {
      return sshFileAccessServers(loadSettings({ strict: true })).includes(serverUrl);
    } catch {
      return false;
    }
  },
  allowServer: (serverUrl) => {
    const settings = loadSettings({ strict: true });
    const servers = sshFileAccessServers(settings);
    if (servers.includes(serverUrl)) return;
    settings.ssh_file_access_servers = [...servers, serverUrl];
    saveSettings(settings);
  },
});
// Preview identity proofs must not approve workspace file access.
const sshPreviewDestinations = createSshHostStore(
  () => path.join(app.getPath("userData"), "ssh-preview-hosts.json"),
  { onChange: onSshDestinationChanged },
);
const sshPreviewHosts = createSshPreviewHosts({
  destination: (serverUrl, hostId) =>
    sshHosts.destination(serverUrl, hostId) ??
    sshPreviewDestinations.destination(serverUrl, hostId),
  verify: verifySshPreviewIdentity,
  record: sshPreviewDestinations.record,
});

/**
 * Ask, in a dialog the page can't draw over, before sessions on a host reached
 * over SSH may open this computer's localhost pages. Null when there is no window to ask in.
 */
async function approveSshPreviewHost(win, serverUrl, destination, needsVerification) {
  if (!win || win.isDestroyed()) return null;
  const { response } = await dialog.showMessageBox(win, {
    type: "question",
    buttons: ["Not now", "Allow"],
    defaultId: 0,
    cancelId: 0,
    message: `Let sessions on "${destination}" open localhost pages?`,
    detail:
      `${new URL(serverUrl).host} says this session runs on the SSH destination "${destination}". ` +
      (needsVerification
        ? "Omnigent will use your SSH config and keys to check its running host identity first. It won't install software, start a host or sign in. "
        : "Omnigent has already checked this destination. ") +
      "Sessions there, and their agents, could then open localhost, 127.0.0.1 and *.localhost pages in the Browser pane. Those are this computer's own ports, including any you forward from that host.\n\n" +
      `Allow only if you recognize "${destination}".`,
  });
  return win.isDestroyed() || windows.get(win)?.serverUrl !== serverUrl ? null : response === 1;
}

/** Persisted trusted remote hosts, reread on each check so hand edits apply. */
const trustedRemoteHostRequests = createTrustedRemoteHostRequests({
  isTrusted: (serverUrl, hostId) => {
    try {
      return isTrustedRemoteContext(
        readTrustedRemoteHosts(loadSettings({ strict: true }).trusted_remote_hosts),
        { serverTarget: serverUrl, sourceHostId: hostId },
        serverUrl,
      );
    } catch {
      return false;
    }
  },
  add: (serverUrl, hostId) => {
    const settings = loadSettings({ strict: true });
    const result = addTrustedRemoteHost(settings.trusted_remote_hosts, serverUrl, hostId);
    if (result.added) {
      settings.trusted_remote_hosts = result.entries;
      saveSettings(settings);
    }
    return result.added;
  },
});

/** Ask in the shell before persisting localhost access for a remote host. */
async function approveTrustedRemoteHost(win, serverUrl, hostId) {
  if (!win || win.isDestroyed()) return null;
  const { response } = await dialog.showMessageBox(win, {
    type: "question",
    buttons: ["Not now", "Trust this host"],
    defaultId: 0,
    cancelId: 0,
    message: `Let sessions on "${new URL(serverUrl).host}" open localhost pages?`,
    detail:
      `Server: ${serverUrl}\nHost ID: ${hostId}\n\n` +
      "Sessions there, and their agents, could then open localhost, 127.0.0.1 and *.localhost pages in the Browser pane. Those are this computer's own ports, including any you forward from that host. Trust stays in place until you remove it in Settings, and the host's port must already be forwarded to this computer.\n\n" +
      "Only trust hosts you recognize with access to this computer's local services.",
  });
  return win.isDestroyed() ? null : response === 1;
}

/**
 * Ask, in a dialog the page can't draw over, before SSH runs with a destination
 * the page suggested. Null when there is no window to ask in.
 */
async function approveSshTarget(win, serverUrl, alias) {
  if (!win || win.isDestroyed()) return null;
  const { host } = new URL(serverUrl);
  const { response } = await dialog.showMessageBox(win, {
    type: "question",
    buttons: ["Not now", "Allow"],
    defaultId: 0,
    cancelId: 0,
    message: `Read session files over SSH for ${host}?`,
    detail:
      `Server: ${serverUrl}\n\n` +
      `${host} says this session's host runs on the SSH destination "${alias}". ` +
      "Omnigent would connect with your SSH config and keys, check that the host is there, and read files from it directly instead of through the server.\n\n" +
      "Allow covers every SSH destination this server suggests from now on, so Omnigent won't ask again for it. To be asked again for its new hosts, remove it from ssh_file_access_servers in the app's settings.json.\n\n" +
      "Allow only if you trust this server.",
  });
  return win.isDestroyed() || windows.get(win)?.serverUrl !== serverUrl ? null : response === 1;
}

function startArcaHostConnect(serverUrl, deps) {
  const finish = arcaIdentities.begin(serverUrl);
  const run = arca.startArcaConnect(serverUrl, {
    ...deps,
    onIdentityUnavailable: (reason) =>
      console.log(`[omnigent] Arca daemon identity unavailable: ${reason}`),
  });
  return { ...run, promise: run.promise.then(finish) };
}

const arcaConnectFlow = createArcaConnectFlow({
  BrowserWindow,
  ipcMain,
  screen,
  pagePath: path.join(__dirname, "..", "arca-connect", "index.html"),
  preloadPath: path.join(__dirname, "arca_connect_preload.js"),
  readAppearance: (parent) =>
    parent?.webContents.executeJavaScript(`(() => {
    const scope = document.querySelector(".omnigent-app");
    const root = scope?.firstElementChild ?? document.documentElement;
    const styles = getComputedStyle(root);
    const dark = Boolean(root.closest(".dark"));
    const properties = [
      "--background", "--card-solid", "--popover", "--popover-foreground", "--muted", "--muted-foreground",
      "--foreground-tertiary", "--secondary", "--border", "--menu-surface-border",
      "--primary-cta", "--primary-cta-foreground", "--ring", "--brand-accent", "--success",
      "--text-ui", "--text-sm", "--ui-font-family"
    ];
    const tokens = Object.fromEntries(properties.map((name) => [name, styles.getPropertyValue(name).trim()]));
    tokens["--popover"] = dark
      ? styles.getPropertyValue("--menu-surface-bg").trim() || tokens["--popover"]
      : "#fff";
    tokens["--danger"] = styles.getPropertyValue("--destructive").trim();
    return { tokens, colorScheme: dark ? "dark" : "light" };
  })()`),
  startConnect: (serverUrl, onOutput) => startArcaHostConnect(serverUrl, { onOutput }),
  startLogin: (serverUrl) => arca.startArcaLogin(serverUrl),
  loginCommandLine: (serverUrl) => {
    try {
      return `arca ${arca.buildLoginArgs(serverUrl).join(" ")}`;
    } catch {
      return "arca ssh isaac omni login …";
    }
  },
  commandLine: (serverUrl) => {
    try {
      return `arca ${arca.buildConnectArgs(serverUrl).join(" ")}`;
    } catch {
      return "arca ssh isaac omni host …"; // the run itself re-validates and fails loud
    }
  },
  log: (message) => console.log(`[omnigent] ${message}`),
});

/** Shell-owned flow for connecting a remote machine over SSH (ssh_connect.js). */
const sshConnectFlow = createSshConnectFlow({
  BrowserWindow,
  ipcMain,
  pagePath: path.join(__dirname, "..", "ssh-connect", "index.html"),
  preloadPath: path.join(__dirname, "ssh_connect_preload.js"),
  startConnect: (serverUrl, destination, hooks) =>
    sshConnect.startSshConnect(serverUrl, destination, {
      hooks,
      openExternal: (url) => shell.openExternal(url),
      readInstallScript: () => {
        const script = cliInstall.resolveInstallScript();
        return script ? fs.readFileSync(script, "utf8") : null;
      },
      log: (message) => console.log(`[omnigent] ${message}`),
    }),
  commandLines: (serverUrl, destination) => sshConnect.describeCommands(serverUrl, destination),
  log: (message) => console.log(`[omnigent] ${message}`),
});

/** How long a negative arca-binary probe is trusted before re-checking PATH. */
const ARCA_PATH_RETRY_MS = 60 * 1000;
let cachedArcaPath = { path: null, checkedAt: 0 };
let arcaProbe = null;

/**
 * Refresh the cached arca binary in the background. A hit is kept for the
 * launch; a miss is re-probed at most once a minute, since the probe spawns a
 * shell. Concurrent callers share one probe.
 *
 * @returns {Promise<string | null>}
 */
function refreshArcaBinary({ previewRecoveryRequested = false } = {}) {
  // With auto-connect off, wait to probe until a preview explicitly requests
  // recovery; that request is the demand signal, not consent to run anything.
  if (!previewRecoveryRequested && !arcaAutoConnectFeatureEnabled()) return Promise.resolve(null);
  if (cachedArcaPath.path && arca.isExecutableFile(cachedArcaPath.path)) {
    return Promise.resolve(cachedArcaPath.path);
  }
  if (Date.now() - cachedArcaPath.checkedAt < ARCA_PATH_RETRY_MS) return Promise.resolve(null);
  arcaProbe ??= arca.resolveArcaPathAsync().then((found) => {
    cachedArcaPath = { path: found, checkedAt: Date.now() };
    arcaProbe = null;
    return found;
  });
  return arcaProbe;
}

/**
 * The cached arca binary, or null. Never blocks: a stale miss kicks off a
 * background re-probe that later calls pick up.
 *
 * @returns {string | null}
 */
function cachedArcaBinary() {
  if (cachedArcaPath.path && arca.isExecutableFile(cachedArcaPath.path)) return cachedArcaPath.path;
  void refreshArcaBinary();
  return null;
}

/**
 * Feature flag for Arca auto-connect, off by default: `OMNIGENT_ARCA_AUTO_CONNECT=1`
 * forces it on, otherwise settings.json `arca_auto_connect: true` enables it.
 * Owner: desktop. Review by 0.16.0: make it default-on and delete this flag,
 * or remove the feature.
 *
 * @returns {boolean}
 */
function arcaAutoConnectFeatureEnabled() {
  return (
    process.env.OMNIGENT_ARCA_AUTO_CONNECT === "1" || loadSettings().arca_auto_connect === true
  );
}

/** Launch-time Arca auto-connect, behind the feature flag above. */
const arcaAutoConnect = createArcaAutoConnect({
  // Auto-connect needs arca itself: the managed flag alone keeps the manual
  // item (which explains what's missing) but shouldn't fail on every launch.
  isEligible: (serverUrl) =>
    arcaAutoConnectFeatureEnabled() &&
    isDatabricksManagedServerUrl(serverUrl) &&
    cachedArcaBinary() !== null,
  startConnect: (serverUrl, onOutput) =>
    startArcaHostConnect(serverUrl, { onOutput, resolveArcaPath: cachedArcaBinary }),
  commandLine: (serverUrl) => {
    try {
      return `arca ${arca.buildConnectArgs(serverUrl).join(" ")}`;
    } catch {
      return null;
    }
  },
  log: (message) => console.log(`[omnigent] ${message}`),
});
/** Agent retry bursts after a deliberate decline should not reopen the prompt immediately. */
const ARCA_PREVIEW_DECLINE_COOLDOWN_MS = 10 * 1000;
const pendingPreviewReconnects = new Set();
const arcaPreviewDeclinedUntil = new Map();

/**
 * The auto-connect opt-in shared by overlapping onboarding connects: how many
 * are running, the preference from before the first of them, and whether any
 * succeeded.
 */
const onboardingArcaOptIn = { pending: 0, baseline: undefined, succeeded: false };
const onboardingArcaSetups = new Map();

/**
 * Onboarding's Arca connect, run through the auto-connect state machine so
 * the window's own launch-time connect joins it instead of racing a second
 * `arca ssh`. Picking Arca opts into auto-connect; overlapping attempts share
 * the opt-in, and the last to finish keeps it only if any of them succeeded.
 * Browser sign-in is canceled when the last setup window closes; a started
 * noninteractive connection may finish in the background.
 *
 * @param {string} serverUrl
 * @param {(line: string) => void} log
 * @param {Electron.WebContents} sender The shell-owned setup page.
 * @returns {Promise<{
 *   ok: boolean,
 *   canceled?: boolean,
 *   alreadyRunning?: boolean,
 *   error?: string,
 *   errorMessage?: string,
 *   errorAction?: string,
 *   authError?: boolean,
 *   errorKind?: import("./arca").ArcaErrorKind,
 * }>}
 */
async function connectOnboardingArca(serverUrl, log, sender) {
  const isClosed = () => sender.isDestroyed();
  const optIn = onboardingArcaOptIn;
  const settings = loadSettings();
  if (optIn.pending === 0) {
    optIn.baseline = settings.arca_auto_connect;
    optIn.succeeded = false;
  }
  optIn.pending += 1;
  settings.arca_auto_connect = true;
  saveSettings(settings);
  let result;
  try {
    await refreshArcaBinary();
    if (isClosed()) {
      result = { ok: false, canceled: true };
    } else {
      // The setup page's Install click authorizes browser sign-in before host startup.
      log(`$ arca ${arcaOnboarding.buildSetupArgs(serverUrl).join(" ")}`);
      log("If sign-in is needed, a browser opens on your laptop. Finish signing in to continue.");
      const target = omnigentCli.normalizeServerUrl(new URL(serverUrl).href);
      let setup = onboardingArcaSetups.get(target);
      if (!setup) {
        setup = { ...arcaOnboarding.startArcaSetup(serverUrl), waiters: 0 };
        onboardingArcaSetups.set(target, setup);
        setup.promise = setup.promise.finally(() => {
          if (onboardingArcaSetups.get(target) === setup) onboardingArcaSetups.delete(target);
        });
      }
      setup.waiters += 1;
      let onClosed;
      const closed = new Promise((resolve) => {
        onClosed = () => resolve({ ok: false, canceled: true });
        sender.once("destroyed", onClosed);
      });
      let prepared;
      try {
        prepared = await Promise.race([setup.promise, closed]);
      } finally {
        sender.removeListener("destroyed", onClosed);
        setup.waiters -= 1;
        // A closed setup window must not cancel another window's sign-in.
        if (setup.waiters === 0 && onboardingArcaSetups.get(target) === setup) {
          onboardingArcaSetups.delete(target);
          setup.cancel();
        }
      }
      if (isClosed()) {
        result = { ok: false, canceled: true };
      } else if (!prepared.ok) {
        result = prepared;
      } else {
        log("Sign-in ready. Connecting Arca…");
        const current = arcaAutoConnect.getStatus(serverUrl);
        // Joining a run already in flight streams nothing, so only a new run shows its command.
        if (current.command && (current.state === "idle" || current.state === "failed")) {
          log(`$ ${current.command}`);
        }
        const status =
          current.state === "failed"
            ? await arcaAutoConnect.retry(serverUrl, log)
            : await arcaAutoConnect.ensure(serverUrl, log);
        result =
          status.state === "online"
            ? { ok: true, alreadyRunning: status.alreadyRunning === true }
            : {
                ok: false,
                error:
                  status.state === "unavailable"
                    ? "The arca CLI was not found on this machine."
                    : (status.error ?? "Couldn't connect Arca."),
              };
      }
    }
  } catch (error) {
    result = { ok: false, error: error instanceof Error ? error.message : String(error) };
  }
  optIn.pending -= 1;
  if (result.ok) optIn.succeeded = true;
  if (optIn.pending === 0 && !optIn.succeeded) {
    const latest = loadSettings();
    if (optIn.baseline === undefined) delete latest.arca_auto_connect;
    else latest.arca_auto_connect = optIn.baseline;
    saveSettings(latest);
  }
  return result;
}

/**
 * Quit-safety timeouts (see the before-quit handler near the end of this
 * file). `let` (not const) so tests can shrink them via testApi.setQuitTimeouts
 * to exercise the force-exit safety nets without waiting seconds in real
 * time. Production code never writes them.
 */
let quitCleanupTimeoutMs = 10000;
let quitInstallFallbackMs = 3000;
// Away-banner delay, `let` for the same reason: wiring tests shrink it via
// testApi.setAwayBannerDelayMs instead of waiting out the real delay.
let awayBannerDelayMs = AWAY_BANNER_DELAY_MS;
// Silent Databricks reconnects: every 5s for a minute, then every 10s for another.
// `let` so wiring tests can shrink it via testApi.setReconnectDelaysMs.
let reconnectDelaysMs = [...Array(12).fill(5_000), ...Array(6).fill(10_000)];
// After that, network failures keep retrying every minute: a VPN can take longer
// than two minutes to come back after wake (e.g. a GlobalProtect sign-in).
// `let` so wiring tests can shrink it via testApi.setReconnectSlowDelayMs.
let reconnectSlowDelayMs = 60_000;
// Chromium waits indefinitely for a server that accepts the connection but never responds.
// `let` so wiring tests can shrink it via testApi.setServerResponseTimeoutMs.
let serverResponseTimeoutMs = 30_000;
// A silent reconnect's IP access list refusals are usually the VPN still connecting
// after wake or idle, so the overlay says the network is blocked only once they have
// lasted this long. `let` so wiring tests can shrink it via testApi.setBlockedHintDelayMs.
let blockedHintDelayMs = 30_000;

/**
 * Permissions the SPA legitimately needs and we auto-grant. The dictation
 * button drives the Web Speech API and a `getUserMedia` audio stream (for the
 * mic level meter); both go through Chromium's permission layer, which in
 * Electron asks the embedder (us) rather than showing Chrome's own prompt.
 * With NO handler wired, Chromium denies by default — which surfaces as a
 * `not-allowed` error the instant `recognition.start()` runs, i.e. "the
 * dictation button does nothing." Grants require an allow-listed permission
 * from the pinned server's top-level page.
 *
 * NOTE: this clears the FIRST of two gates. Web Speech `SpeechRecognition`
 * also relies on Google's cloud speech backend keyed to official Chrome
 * builds, which Electron's Chromium lacks — so even with the mic permission
 * granted, recognition may still fail (typically a `network` error). The web
 * app already degrades gracefully there (the button reports "Dictation
 * unavailable" rather than crashing); a fully reliable in-app dictation would
 * need a MediaRecorder + server-side transcription fallback. See the README.
 *
 * ``clipboard-sanitized-write`` backs ``navigator.clipboard.writeText`` —
 * without it every "copy" button in the SPA silently fails (Chromium
 * denies when a permission-check handler is wired and returns false).
 * Sanitized write only lets the page PUT text on the clipboard from a
 * user gesture; ``clipboard-read`` stays denied.
 * ``fullscreen`` lets recordings use native fullscreen controls on the
 * pinned server's top-level page.
 */
const GRANTED_PERMISSIONS = new Set([
  "media",
  "audioCapture",
  "mediaKeySystem",
  "clipboard-sanitized-write",
  "fullscreen",
]);

/**
 * Chromium's Local Network Access permission names, handled separately from
 * GRANTED_PERMISSIONS because their trust scope is different
 * (localhost-trusted origins, not just pinned ones — see
 * isLocalhostTrustedOrigin). Two names because Chromium renamed the
 * permission: ``loopback-network`` is the granular Chromium 145+ name
 * (valid in Electron 45's Chromium 156, and the one Okta FastPass queries
 * FIRST), ``local-network-access`` the older aggregate it falls back to.
 *
 * The localhost fetches themselves are NOT gated in Electron 45 (Chromium's
 * LNA checks are disabled; verified empirically, including with
 * LocalNetworkAccessChecks force-enabled). But
 * ``navigator.permissions.query({name: ...})`` for these routes through the
 * permission handlers, and IdP device-trust scripts (e.g. Okta FastPass)
 * treat a "denied" answer as fatal — they surface
 * CHROME_LOCAL_NETWORK_ACCESS_DENIED_ERROR without ever attempting their
 * localhost probe. So both names must report "granted" for the pages the
 * localhost CORS layer trusts.
 */
const LNA_PERMISSIONS = new Set(["local-network-access", "loopback-network"]);

/**
 * Origin of a webContents' top-level (main-frame) page, or null when the
 * webContents is absent or already destroyed. Electron passes a null
 * webContents to the permission-check handler for some permission types —
 * null here means "deny", never "skip the check".
 *
 * @param {Electron.WebContents | null} webContents
 * @returns {string | null}
 */
function topLevelOrigin(webContents) {
  if (!webContents || webContents.isDestroyed()) return null;
  return originOf(webContents.getURL());
}

/**
 * Audio permissions whose grant must also open the macOS system mic gate.
 * Without the OS grant, macOS hands Chromium silence and speech still fails
 * even after the in-app permission is allowed.
 */
const MIC_PERMISSIONS = new Set(["media", "audioCapture"]);

/**
 * On macOS, ask the OS for microphone consent (the system TCC prompt) before
 * answering an in-app mic permission grant. Deliberately lazy — called only
 * when the page actually requests the mic (user clicked dictate), never at
 * startup. Resolves regardless of the user's choice: a denial is the user's
 * decision, and the in-app error path handles the resulting silence.
 *
 * @returns {Promise<void>}
 */
async function ensureSystemMicAccess() {
  if (process.platform !== "darwin" || !systemPreferences.askForMediaAccess) return;
  try {
    await systemPreferences.askForMediaAccess("microphone");
  } catch {
    // Best-effort; the in-app error path handles a closed system gate.
  }
}

/**
 * Wire Chromium's permission request/check to our allow-list. Audio grants
 * additionally chain through the macOS system mic prompt (lazily, on first
 * actual mic request) so the OS-level gate is open too.
 */
/**
 * Answer for the Local Network Access permission: granted when the
 * requesting page's origin is localhost-trusted (see
 * isLocalhostTrustedOrigin) and — when Chromium attributes the
 * request/check to a webContents — the requesting page is its top-level
 * page. Permission *checks* (the permissions.query path) can arrive with a
 * null webContents; those are allowed on origin trust alone, because the
 * answer is advisory in Electron 45 — it gates nothing beyond what fetch
 * already allows, and a "denied" would falsely turn away IdP scripts that
 * probe before fetching.
 *
 * @param {string | undefined} requestingUrl Full URL or origin of the
 *   requesting page.
 * @param {Electron.WebContents | null} webContents
 * @returns {boolean}
 */
function lnaPermissionGranted(requestingUrl, webContents) {
  const origin = originOf(requestingUrl ?? "");
  if (!isLocalhostTrustedOrigin(origin)) return false;
  const top = topLevelOrigin(webContents);
  return top === null || top === origin;
}

function registerPermissions() {
  const ses = session.defaultSession;
  // Fires when the page actively requests a permission (getUserMedia, speech).
  // Grants require an allow-listed permission AND a requesting page on an
  // origin some window is pinned to AND that the requesting page IS the
  // top-level page (same origin as the webContents' main frame) — so a
  // pinned-origin iframe embedded in a hostile page, and any page reached
  // via auth redirects or links on foreign origins, gets nothing.
  // local-network-access is the one exception with its own, wider scope.
  ses.setPermissionRequestHandler((webContents, permission, callback, details) => {
    if (LNA_PERMISSIONS.has(permission)) {
      callback(lnaPermissionGranted(details.requestingUrl, webContents));
      return;
    }
    const granted =
      GRANTED_PERMISSIONS.has(permission) &&
      isPinnedServerUrl(details.requestingUrl) &&
      originOf(details.requestingUrl ?? "") === topLevelOrigin(webContents);
    if (granted && MIC_PERMISSIONS.has(permission)) {
      // Surface the OS prompt now (first dictate click), then answer.
      void ensureSystemMicAccess().then(() => callback(true));
      return;
    }
    callback(granted);
  });
  // Fires for synchronous capability checks (some Chromium paths use this
  // instead of the async request); keep the two in lockstep.
  ses.setPermissionCheckHandler((webContents, permission, requestingOrigin) => {
    if (LNA_PERMISSIONS.has(permission)) {
      return lnaPermissionGranted(requestingOrigin, webContents);
    }
    return (
      GRANTED_PERMISSIONS.has(permission) &&
      isPinnedServerUrl(requestingOrigin) &&
      originOf(requestingOrigin ?? "") === topLevelOrigin(webContents)
    );
  });
}

/**
 * True when an origin is the CURRENT top-level page of some open, pinned
 * shell window — i.e. a page the user navigated to in-window from a server
 * they explicitly connected to. Auth flows redirect the window's main
 * frame through SSO/IdP origins that can't be known in advance (e.g.
 * ``abc.aws.databricksapps.com`` → an SSO domain that probes a localhost
 * helper), and this is what lets those pages reach localhost while the
 * user is actually on them. The reachable set stays narrow because this
 * iterates `windows`, which OAuth popups never join (they get their own,
 * equally narrow trust — see isCurrentPopupOrigin) — and links and every
 * other window.open leave for the external browser. Unpinned windows (the
 * setup page) confer nothing, and an iframe never matches because this
 * checks the main frame's origin only.
 *
 * @param {string} origin e.g. ``"https://login.example.com"``.
 * @returns {boolean}
 */
function isCurrentWindowOrigin(origin) {
  for (const [win, state] of windows) {
    if (state.origin === null || win.isDestroyed()) continue;
    if (originOf(win.webContents.getURL()) === origin) return true;
  }
  return false;
}

/**
 * Popup counterpart of isCurrentWindowOrigin, same rationale: IdP
 * device-trust scripts (Okta FastPass) must reach their localhost helper
 * from inside the sign-in popup too, and fail closed when denied. Same
 * narrowness: popups only START on allowlisted hosts (popupPolicy.js),
 * only the main frame counts, and a closed popup confers nothing.
 *
 * @param {string} origin e.g. ``"https://company.okta.com"``.
 * @returns {boolean}
 */
function isCurrentPopupOrigin(origin) {
  for (const popup of oauthPopups) {
    if (popup.isDestroyed()) continue;
    if (originOf(popup.webContents.getURL()) === origin) return true;
  }
  return false;
}

/**
 * The trust predicate for localhost access, shared by the CORS injection
 * (registerLocalhostAccess) and the Local Network Access permission answer
 * (lnaPermissionGranted). An origin is trusted when it is: an origin some
 * window is pinned to (a server the user explicitly connected to), the
 * current top-level page of a pinned window or of a live OAuth popup
 * (SSO/IdP pages reached via auth redirects — see isCurrentWindowOrigin /
 * isCurrentPopupOrigin), or hand-listed in settings.json under
 * ``localhost_allowed_origins`` (escape hatch for pages that need
 * localhost while NOT being the visible top-level page).
 *
 * @param {string | null} origin e.g. ``"https://login.example.com"``.
 * @returns {boolean}
 */
function isLocalhostTrustedOrigin(origin) {
  if (!origin) return false;
  if (isPinnedServerUrl(origin)) return true;
  if (isCurrentWindowOrigin(origin)) return true;
  if (isCurrentPopupOrigin(origin)) return true;
  const extra = loadSettings().localhost_allowed_origins;
  return Array.isArray(extra) && extra.includes(origin);
}

/**
 * True when a webContents id belongs to a live OAuth popup.
 *
 * @param {number} webContentsId
 * @returns {boolean}
 */
function isOauthPopupWebContentsId(webContentsId) {
  for (const popup of oauthPopups) {
    if (!popup.isDestroyed() && popup.webContents.id === webContentsId) return true;
  }
  return false;
}

/**
 * First-look response hook (composed into localhost_cors's single
 * onHeadersReceived registration): strip COOP from main-frame responses
 * inside tracked OAuth popups so a sign-in hop can't sever window.opener —
 * the "first sign-in fails, retry works" flake (see
 * OPENER_SEVERING_HEADERS in popupPolicy.js). Every other window keeps
 * provider COOP untouched.
 *
 * @param {Electron.OnHeadersReceivedListenerDetails} details
 * @returns {Electron.HeadersReceivedResponse | null}
 */
function popupResponseHeadersHook(details) {
  if (details.resourceType !== "mainFrame") return null;
  if (typeof details.webContentsId !== "number") return null;
  if (!isOauthPopupWebContentsId(details.webContentsId)) return null;
  const stripped = stripCrossOriginOpenerHeaders(details.responseHeaders);
  return stripped ? { responseHeaders: stripped } : null;
}

/**
 * The saved custom request headers (null until first read): the request hook
 * asks on every request. Saving from the editor clears it.
 *
 * @type {{ name: string, value: string }[] | null}
 */
let cachedCustomRequestHeaders = null;

/**
 * The custom request headers in effect: the saved list while the Debug menu
 * is enabled, else none (a build without the menu could not clear them).
 *
 * @returns {{ name: string, value: string }[]}
 */
function activeCustomRequestHeaders() {
  cachedCustomRequestHeaders ??= savedCustomRequestHeaders(loadSettings().custom_request_headers);
  if (cachedCustomRequestHeaders.length === 0) return cachedCustomRequestHeaders;
  // Asked every time, not cached: the Debug menu can be turned off while running.
  return developerModeEnabled() ? cachedCustomRequestHeaders : [];
}

/**
 * First-look request hook (composed into localhost_cors's single
 * onBeforeSendHeaders registration): add the developer's custom request
 * headers to requests bound for a server some window is connected to.
 */
const customRequestHeadersHook = createCustomRequestHeadersHook({
  getHeaders: activeCustomRequestHeaders,
  isServerOrigin: isPinnedServerUrl,
});

/**
 * Allow pages on trusted origins to call localhost services (auth helpers,
 * local runners) by injecting CORS/preflight headers on localhost responses
 * — see localhost_cors.js for the mechanism and isLocalhostTrustedOrigin
 * for the trust scope. The OAuth-popup COOP strip and the custom request
 * headers compose in here because Electron allows one listener per webRequest
 * event per session.
 */
function registerLocalhostAccess() {
  registerLocalhostCors(
    session.defaultSession,
    isLocalhostTrustedOrigin,
    popupResponseHeadersHook,
    // The hook widens the request listener from localhost to every request, so
    // only a build with the Debug menu pays for it. Developer mode is read at
    // launch, like the menu itself.
    developerModeEnabled() ? customRequestHeadersHook : undefined,
  );
}

// Per-window timestamp of the last expired-session reload, so a host whose SSO
// stays expired doesn't reload-loop. An expired session redirects EVERY API
// call to the login page (many redirects per second — and the reload itself
// triggers fresh API calls), so a "once until next navigation" guard would
// clear on its own reload and loop. A minimum interval caps reloads to one per
// window per interval regardless: enough to re-run the host's auth challenge,
// never a tight loop. In the normal case the gate full-page-redirects the
// reload's top-level navigation to its login page, so no further API calls
// (hence no further redirects) fire anyway.
const lastExpiryReloadAt = new WeakMap();
const EXPIRY_RELOAD_MIN_INTERVAL_MS = 15_000;

// Read the rollback preference once: a running connection must never change auth modes.
let databricksAuthMode;
let databricksAuth;
let oidcAuth;
const connectionAttempts = new WeakMap();
// Workspaces whose stored credentials minted a session Databricks then rejected;
// the next Connect signs in through the browser instead of retrying them.
const databricksBrowserSignInRequired = new Set();
// Workspaces being signed out. A connection to one waits until sign-out has
// cleared its credentials, so it can't sign back in with the old account.
const databricksSignOuts = new Map();

function abortConnectionAttempt(win, message = "Connection superseded") {
  const attempt = connectionAttempts.get(win);
  if (!attempt) return;
  connectionAttempts.delete(win);
  connectionLoading.hide(win, attempt);
  attempt.pending = false;
  attempt.controller.abort(Object.assign(new Error(message), { name: "AbortError" }));
}

function beginConnectionAttempt(win, requestId) {
  abortConnectionAttempt(win);
  const attempt = { controller: new AbortController(), requestId, pending: true };
  connectionAttempts.set(win, attempt);
  return attempt;
}

function reportConnectionProgress(win, attempt, phase) {
  if (!attempt.requestId || win.isDestroyed() || connectionAttempts.get(win) !== attempt) return;
  win.webContents.send("omnigent:connection-progress", { requestId: attempt.requestId, phase });
}

function usesBrowserAuth(url) {
  if (databricksAuthMode === undefined) {
    databricksAuthMode = readDatabricksAuthMode({
      registerDefaults: systemPreferences.registerDefaults?.bind(systemPreferences),
      getUserDefault: systemPreferences.getUserDefault?.bind(systemPreferences),
    });
    console.log(`[omnigent] databricks auth: selected workspace auth mode=${databricksAuthMode}`);
  }
  return usesDatabricksBrowserAuth(url, databricksAuthMode);
}

// Chromium net errors that mean the host could not be reached at all.
const UNREACHABLE_NET_ERRORS = new Set([
  -7, // TIMED_OUT
  -21, // NETWORK_CHANGED
  -100, // CONNECTION_CLOSED
  -101, // CONNECTION_RESET
  -102, // CONNECTION_REFUSED
  -104, // CONNECTION_FAILED
  -105, // NAME_NOT_RESOLVED
  -106, // INTERNET_DISCONNECTED
  -109, // ADDRESS_UNREACHABLE
  -118, // CONNECTION_TIMED_OUT
  -137, // NAME_RESOLUTION_FAILED
]);

// Pending silent reconnects behind the overlay: win → { serverUrl, returnUrl,
// attempt, timer, hint, finalMessage, network, blocked, blockedHintAt, hintTimer }.
const reconnects = new WeakMap();

function cancelReconnect(win) {
  const state = reconnects.get(win);
  clearTimeout(state?.timer);
  clearTimeout(state?.hintTimer);
  reconnects.delete(win);
  reconnectOverlay.hide(win);
  if (state) setActiveNativePaneAttached(win, true);
}

function setActiveNativePaneAttached(win, attached) {
  const registry = windows.get(win)?.browserRegistry;
  const view = registry?.get(registry.activeConversationId())?.view;
  if (view?.nativeBrowserPane) view.setAttached(attached);
}

/** Return to setup with a pre-filled server and an optional error message. */
function showConnectFailure(win, url, message) {
  const params = new URLSearchParams({ url });
  if (message) params.set("error", message);
  else params.set("step", "server");
  if (windows.get(win)?.ephemeral) params.set("ephemeral", "1");
  pinWindow(win, null); // back on the setup page → no trusted origin
  void loadSetupPage(win, params.toString());
}

/** Cancel on the overlay: stop reconnecting and show the final message. */
function stopReconnect(win) {
  const state = reconnects.get(win);
  if (!state) return cancelReconnect(win);
  console.log("[omnigent] databricks auth: reconnect cancelled", {
    origin: originOf(state.serverUrl),
    attempt: state.attempt,
  });
  // An in-flight attempt may have re-pinned the window; hold it for setup again.
  databricksAuth?.rejectConnection(win);
  showConnectFailure(win, state.serverUrl, state.finalMessage);
}

/**
 * Arm the next silent reconnect for a transient failure and show the overlay;
 * false once the schedule runs out. `finalMessage` is what Cancel shows. A
 * `network` failure (unreachable, or blocked by the IP access list) never runs
 * out: past the fast schedule it retries every reconnectSlowDelayMs. A `blocked`
 * failure's hint waits until the refusals have lasted blockedHintDelayMs, unless
 * they started with an explicit Connect.
 */
function scheduleReconnect(
  win,
  serverUrl,
  returnUrl,
  { hint, finalMessage, network = false, blocked = false, interactive = false },
) {
  // A panel never retries behind the overlay: the failure then loads setup, which closes a panel
  // instead (see loadSetupPage), and the next open builds it again.
  if (!isMainWindow(win)) return false;
  restartReconnectsOnWake();
  const previous = reconnects.get(win);
  const same = previous?.serverUrl === serverUrl;
  clearTimeout(previous?.timer);
  clearTimeout(previous?.hintTimer);
  const attempt = same ? previous.attempt : 0;
  const delayMs = reconnectDelaysMs[attempt] ?? (network ? reconnectSlowDelayMs : undefined);
  if (delayMs === undefined) return false;
  const now = Date.now();
  const previousHintAt = same ? previous.blockedHintAt : null;
  const blockedHintAt = interactive ? now : (previousHintAt ?? now + blockedHintDelayMs);
  const state = {
    serverUrl,
    // Never logged: it can name a conversation.
    returnUrl: returnUrl ?? (same ? previous.returnUrl : undefined) ?? serverUrl,
    attempt: attempt + 1,
    timer: null,
    hintTimer: null,
    hint,
    finalMessage,
    network,
    blocked,
    blockedHintAt: blocked ? blockedHintAt : null,
  };
  const origin = originOf(serverUrl);
  console.log("[omnigent] databricks auth: reconnect scheduled", {
    origin,
    attempt: state.attempt,
    delayMs,
  });
  const fire = () => {
    // Cancel, Change Server, a new connection, or closing the window cleared it.
    if (win.isDestroyed() || reconnects.get(win) !== state) return;
    // Offline: check again soon, without using up an attempt that can't succeed.
    if (!net.isOnline()) {
      state.timer = setTimeout(fire, reconnectDelaysMs[0] ?? delayMs);
      return;
    }
    // Another load (e.g. a deep link) is already reconnecting this window.
    if (connectionAttempts.get(win)?.pending) return;
    console.log("[omnigent] databricks auth: reconnecting", { origin, attempt: state.attempt });
    // Another transient failure re-enters scheduleReconnect with this state still set.
    loadServerUrl(win, serverUrl, undefined, { loadUrl: state.returnUrl }).catch((error) => {
      if (error.name === "AbortError" && reconnects.get(win) === state) cancelReconnect(win);
    });
  };
  state.timer = setTimeout(fire, delayMs);
  reconnects.set(win, state);
  const hintDelayMs = blocked ? state.blockedHintAt - now : 0;
  setActiveNativePaneAttached(win, false);
  reconnectOverlay.show(win, hintDelayMs > 0 ? "" : hint);
  if (hintDelayMs > 0) {
    state.hintTimer = setTimeout(() => {
      if (reconnects.get(win) === state) reconnectOverlay.show(win, hint);
    }, hintDelayMs);
  }
  return true;
}

let restartsReconnectsOnWake = false;

/**
 * Waking or unlocking the Mac starts pending reconnects' fast schedule (and the
 * wait before a blocked-network hint) over, so a VPN that comes back after wake
 * is picked up within seconds.
 */
function restartReconnectsOnWake() {
  if (restartsReconnectsOnWake) return;
  restartsReconnectsOnWake = true;
  const restart = (reason) => {
    for (const win of windows.keys()) {
      const state = reconnects.get(win);
      if (!state || win.isDestroyed()) continue;
      console.log("[omnigent] databricks auth: reconnect restarted", {
        origin: originOf(state.serverUrl),
        reason,
      });
      state.attempt = 0;
      state.blockedHintAt = null;
      if (!scheduleReconnect(win, state.serverUrl, state.returnUrl, state)) stopReconnect(win);
    }
  };
  powerMonitor.on("resume", () => restart("resume"));
  powerMonitor.on("unlock-screen", () => restart("unlock-screen"));
}

/** Network advice for an unreachable workspace, or one whose IP access list blocked us. */
function networkHint(serverUrl, blocked) {
  if (databricksInternalFeaturesEnabled() && isDatabricksManagedServerUrl(serverUrl)) {
    return "Check that you're connected to the VPN";
  }
  return blocked ? "Connect from a network the workspace allows" : "Check your network connection";
}

/** Overlay hint while reconnecting. */
function reconnectingHint(serverUrl, blocked = false) {
  const hint = `${networkHint(serverUrl, blocked)}.`;
  return blocked ? `Databricks blocked this network. ${hint}` : hint;
}

/** Setup-page message once reconnecting stops. */
function unreachableMessage(serverUrl, blocked = false) {
  const problem = blocked ? "Databricks blocked this network." : "Couldn't reach Databricks.";
  return `${problem} ${networkHint(serverUrl, blocked)}, then click Connect.`;
}

const UNAVAILABLE_HINT = "Databricks isn't responding.";

function showDatabricksAuthRequired(
  win,
  failedUrl,
  error,
  { returnUrl: failedReturnUrl, interactive = false } = {},
) {
  if (win.isDestroyed()) return;
  diagnostics.record("auth_required", {
    origin: originOf(failedUrl),
    phase: "databricks",
    code: error.errorCode,
    status: error.status,
    requestId: error.requestId,
  });
  console.warn("[omnigent] databricks auth: connection requires sign-in", {
    origin: originOf(failedUrl),
    phase: error.phase ?? "authentication",
    status: error.status,
    errorCode: error.errorCode,
    requestId: error.requestId,
  });
  if (error.errorCode === SESSION_REJECTED) {
    databricksBrowserSignInRequired.add(originOf(failedUrl));
  }
  const expired = error.errorCode === "NO_REFRESH_TOKEN" || error.errorCode === "invalid_grant";
  const transient = isTransientRenewalError(error);
  const resumable = transient && error.resumable !== false;
  // Offline, Connect can't discover a bare workspace root's UI mount: retry the mount itself.
  const mounted = (resumable && databricksWorkspaceUiUrl(failedUrl)) || null;
  const serverUrl = mounted ?? failedUrl;
  const returnUrl =
    mounted && (!failedReturnUrl || failedReturnUrl === failedUrl) ? mounted : failedReturnUrl;
  const blocked = error.errorCode === IP_ACL_BLOCKED;
  const unreachable = transient && (error.status == null || blocked);
  let message =
    error.errorCode === "NO_STORED_TOKEN"
      ? null
      : "Couldn't sign in to Databricks. Please try again.";
  if (expired) message = "Session expired. Connect to sign in again.";
  else if (unreachable) message = unreachableMessage(serverUrl, blocked);
  // The page stays under the overlay, but no longer trusted or allowed to navigate.
  databricksAuth?.rejectConnection(win);
  pinWindow(win, null);
  setWindowServerUrl(win, null);
  win.webContents.stop();
  const retrying =
    resumable &&
    scheduleReconnect(win, serverUrl, returnUrl, {
      hint: unreachable ? reconnectingHint(serverUrl, blocked) : UNAVAILABLE_HINT,
      finalMessage: message,
      network: unreachable,
      blocked,
      interactive,
    });
  if (!retrying) showConnectFailure(win, serverUrl, message);
}

function getDatabricksAuth() {
  databricksAuth ??= createDatabricksAuth({
    session: session.defaultSession,
    ensureSession: ensureDatabricksSession,
    getWindow: (id) =>
      [...windows.keys()].find((win) => !win.isDestroyed() && win.webContents.id === id),
    getOrigin: (win) => (usesBrowserAuth(pinnedOrigin(win)) ? pinnedOrigin(win) : null),
    onAuthRequired: showDatabricksAuthRequired,
    isSetupUrl: isSetupPageUrl,
  });
  return databricksAuth;
}

/** Whether a window signs in to its OIDC server through the system browser. */
function usesOidcBrowserAuth(win) {
  return windows.get(win)?.authKind === "oidc";
}

/** The connect-screen message for an OIDC session that can't continue. */
function oidcSignInMessage(serverUrl, error, serverName) {
  const server = serverDisplayName(serverUrl, serverName);
  switch (error?.code) {
    case "SIGNED_OUT":
      return null;
    case "SIGN_OUT_INCOMPLETE":
      return signOutIncompleteMessage(server);
    case "expired_token":
      return `Your sign-in to ${server} has expired. Select Connect to sign in again in your browser.`;
    case "invalid_grant":
      return `${server} ended your session. Select Connect to sign in again in your browser.`;
    case "NO_STORED_TOKEN":
      return `Sign in to ${server} to continue. Select Connect to open your browser.`;
    case "SESSION_REJECTED":
      return `${server} didn't accept the session. Select Connect to sign in again in your browser.`;
    case "network":
      return `Couldn't reach ${server}. Check your connection and try again.`;
    case "timed_out":
      return `Sign-in to ${server} timed out. Select Connect to try again.`;
    case "browser_unavailable":
      return `Couldn't open your browser to sign in to ${server}.`;
    default: {
      // The server's own reason (e.g. a disallowed email domain), kept short.
      const reason =
        typeof error?.description === "string" ? error.description.trim().slice(0, 200) : "";
      return reason
        ? `Couldn't sign in to ${server}: ${reason}`
        : `Couldn't sign in to ${server}. Select Connect to try again.`;
    }
  }
}

/** Return an OIDC window to the connect screen, explaining why. */
function showOidcAuthRequired(win, serverUrl, error, serverName = null) {
  if (win.isDestroyed()) return;
  diagnostics.record("auth_required", {
    origin: originOf(serverUrl),
    phase: "oidc",
    code: error?.code,
  });
  console.warn("[omnigent] oidc auth: connection requires sign-in", {
    origin: originOf(serverUrl),
    code: error?.code,
  });
  const params = new URLSearchParams({ url: serverUrl });
  const message = oidcSignInMessage(serverUrl, error, serverName);
  if (message) params.set("error", message);
  if (windows.get(win)?.ephemeral) params.set("ephemeral", "1");
  oidcAuth?.detach(win);
  pinWindow(win, null);
  setWindowServerUrl(win, null);
  win.webContents.stop();
  void loadSetupPage(win, params.toString());
}

function getOidcAuth() {
  oidcAuth ??= createOidcAuth({
    session: session.defaultSession,
    credentials: oidcCredentials,
    getOrigin: (win) => (usesOidcBrowserAuth(win) ? pinnedOrigin(win) : null),
    onAuthRequired: showOidcAuthRequired,
    onSignedOut: (win, serverUrl, { complete = true } = {}) =>
      showOidcAuthRequired(win, serverUrl, {
        code: complete ? "SIGNED_OUT" : "SIGN_OUT_INCOMPLETE",
      }),
  });
  return oidcAuth;
}

/**
 * The OIDC session cookie to sign in with, or null for in-window sign-in. Read
 * from the manifest; when it couldn't be fetched, the server's last known OIDC
 * setup is used so a network blip never loads its IdP inside the window.
 */
function oidcSessionCookie(serverUrl, manifest, ephemeral) {
  const origin = originOf(serverUrl);
  if (manifest.manifestVersion >= 1) {
    const cookie = manifest.auth?.mode === "oidc" ? manifest.auth.sessionCookie : null;
    if (!cookie && !ephemeral) rememberOidcServer(serverUrl, null);
    return cookie;
  }
  const known = loadSettings().oidc_servers?.[origin];
  return (
    parseManifestAuth({ mode: "oidc", session_cookie: known }, serverUrl)?.sessionCookie ?? null
  );
}

/** Record (or clear) a server's OIDC session cookie, as settings.oidc_servers. */
function rememberOidcServer(serverUrl, cookieName) {
  const origin = originOf(serverUrl);
  if (!origin) return;
  const settings = loadSettings();
  const raw = settings.oidc_servers;
  const known = raw && typeof raw === "object" && !Array.isArray(raw) ? { ...raw } : {};
  if ((known[origin] ?? null) === cookieName) return;
  if (cookieName) known[origin] = cookieName;
  else Reflect.deleteProperty(known, origin);
  settings.oidc_servers = known;
  saveSettings(settings);
}

/** Bring a window back to the front after the user signed in in their browser. */
function focusAfterBrowserSignIn(win) {
  // A panel comes on screen only through ⇧⌘Space, and never activates the app.
  if (win.isDestroyed() || !isMainWindow(win)) return;
  if (win.isMinimized()) win.restore();
  win.show();
  win.focus();
  if (process.platform === "darwin") app.focus({ steal: true });
}

/** Embedded-auth connections retain their existing reload-to-sign-in recovery. */
function registerSessionExpiryAccess() {
  registerSessionExpiryReload(
    session.defaultSession,
    (origin) =>
      !usesBrowserAuth(origin) &&
      ![...windows].some(([win, state]) => state.origin === origin && usesOidcBrowserAuth(win)) &&
      isPinnedServerUrl(origin),
    (origin) => {
      const now = Date.now();
      for (const [win, state] of windows) {
        if (state.origin !== origin || win.isDestroyed()) continue;
        const last = lastExpiryReloadAt.get(win) ?? 0;
        if (now - last < EXPIRY_RELOAD_MIN_INTERVAL_MS) continue;
        lastExpiryReloadAt.set(win, now);
        win.webContents.reload();
      }
    },
  );
}

/**
 * Override the macOS dock icon at runtime. In `electron .` (dev) the dock tile
 * name AND icon are read from the generic prebuilt Electron.app bundle, so they
 * show "Electron" + the atom logo; the correct name/icon only land in a
 * packaged build (electron-builder reads productName + icon.icns). We can't
 * change the dock NAME in dev, but `app.dock.setIcon` lets us at least show an
 * icon. Dev builds, packaged or not, show the amber dev icon so they stand
 * apart from an installed Omnigent. No-op off macOS / if the image fails to load.
 */
function applyDockIcon() {
  if (process.platform !== "darwin" || !app.dock) return;
  // Release builds keep the bundle icon (Assets.car / icon.icns), which has
  // dynamic-icon support.
  if (!isDevBuild) return;
  const img = nativeImage.createFromPath(path.join(__dirname, "..", "icons", "dev", "icon.png"));
  if (!img.isEmpty()) app.dock.setIcon(img);
}

/**
 * Per-window shell state. The app is multi-window (Server → New Window):
 * every window is an independent BrowserWindow, so a user can view two
 * conversations side by side.
 *
 * Each window is *pinned* to the one server origin the user explicitly
 * connected it to. The pin is the shell's trust boundary: privileged IPC
 * (notifications, badge) and permission grants are honored only for pages
 * on the pinned origin. Embedded-auth connections may navigate through external
 * identity providers. Databricks browser-auth connections block workspace login
 * navigation and leave authentication to the shell.
 *
 * @typedef {Object} WindowState
 * @property {string | null} origin Origin (e.g. ``"http://localhost:8000"``)
 *   this window is pinned to, or null while it shows the bundled setup page.
 * @property {boolean} ephemeral True for multi-server windows whose
 *   connection must not be persisted to settings.
 * @property {number} badgeCount The unread count this window's SPA last
 *   reported. Each SPA instance reports its server's app-wide unread count,
 *   so the OS badge aggregates per distinct ORIGIN (not per window — two
 *   windows on the same server report the same number and must not be
 *   double-counted), then sums across origins.
 * @property {ReturnType<typeof createBrowserViewRegistry>} [browserRegistry]
 *   Per-conversation embedded-browser view registry for this window.
 * @property {boolean} [unresponsive] True while the page is hung, so Close closes the
 *   window instead of waiting on it.
 * @property {import("./desktopCommands").DesktopCommandState | null} [desktopCommands]
 *   Menu commands this window's SPA last reported it can act on (see
 *   desktopCommands.js); absent until a supporting web bundle reports.
 * @property {string | null} [shownConversationId] The conversation this window's
 *   page reported it has loaded; absent or null until it does.
 *
 * @type {Map<BrowserWindow, WindowState>}
 */
const windows = new Map();
// Agent browser views could load the desktop's own Omnigent servers over loopback. Loopback URLs
// on those servers' ports are refused under each loopback name in embedded views; other loopback ports stay open.
const omnigentPorts = createOmnigentPortsReader({
  // Only windows pinned to a server; one sent back to setup no longer holds its URLs.
  serverUrls: () =>
    [...windows.values()].filter((state) => state?.origin).map((state) => state.serverUrl),
  readPidfile: () => omnigentCli.readLocalServerPidfile(),
});
// This machine's non-loopback interface addresses, which agent browser views refuse like internal ones.
const ownAddresses = createOwnAddressesReader();

/**
 * Live OAuth popup child windows (see hardenOauthPopup). Tracked apart
 * from `windows` on purpose: a popup gains NO shell-window privileges —
 * its only grant is localhost trust for its CURRENT top-level page
 * (isCurrentPopupOrigin), because IdP device-trust checks (Okta FastPass)
 * probe a localhost helper from inside the popup too.
 *
 * @type {Set<BrowserWindow>}
 */
const oauthPopups = new Set();

/**
 * Recompute the app-wide dock/taskbar badge: take each distinct pinned
 * origin's count (max across that origin's windows, which report the same
 * server-wide number modulo timing) and sum across origins.
 * `app.setBadgeCount(0)` clears it (macOS dock, Linux Unity launcher;
 * unsupported on Windows at the app level — Electron returns false there
 * and we don't paper over it).
 *
 * The total AND `app.setBadgeCount`'s boolean return are logged so a "badge
 * never shows" report is diagnosable from the terminal running `npm start`:
 * `true` means the OS accepted the count (so any miss is a Dock /
 * Notification-Center display setting), `false` means the platform rejected
 * it (e.g. Windows app-level, or macOS without a Dock tile).
 */
function updateBadge() {
  /** @type {Map<string, number>} max reported count per pinned origin */
  const perOrigin = new Map();
  for (const state of windows.values()) {
    if (!state.origin) continue;
    perOrigin.set(state.origin, Math.max(perOrigin.get(state.origin) ?? 0, state.badgeCount));
  }
  let total = 0;
  for (const count of perOrigin.values()) total += count;
  const ok = app.setBadgeCount(total);
  console.log(`[omnigent] setBadgeCount(${total}) -> ${ok}`);
}

/**
 * Hostnames are prefixed onto notification titles only when windows are
 * pinned to more than one distinct server (multi-server) — with a
 * single server the prefix would be pure noise.
 *
 * @returns {boolean}
 */
function multipleServersActive() {
  const origins = new Set();
  for (const state of windows.values()) {
    if (state.origin) origins.add(state.origin);
  }
  return origins.size > 1;
}

/**
 * Parse a URL string into its origin, or null when it isn't a valid URL.
 * Used wherever a URL crosses a trust/persistence boundary (saved settings,
 * IPC sender frames) and a parse failure must not throw.
 *
 * @param {string} url e.g. ``"http://localhost:8000/conversations/3"``
 * @returns {string | null} e.g. ``"http://localhost:8000"``, or null.
 */
function originOf(url) {
  try {
    return new URL(url).origin;
  } catch {
    return null;
  }
}

/**
 * Read the origin a window is pinned to.
 *
 * @param {BrowserWindow | null | undefined} win
 * @returns {string | null} The pinned origin, or null when the window is
 *   unknown or still on the setup page.
 */
function pinnedOrigin(win) {
  return (win && windows.get(win)?.origin) ?? null;
}

/**
 * True when a URL (or origin string) belongs to an origin some open window
 * is currently pinned to — i.e. a server the user explicitly connected to.
 * Used to scope permission grants, which are per-session rather than
 * per-window, to the set of user-chosen servers.
 *
 * @param {string | undefined} url A full URL or bare origin, e.g.
 *   ``"http://localhost:8000/chat"`` or ``"http://localhost:8000"``.
 * @returns {boolean}
 */
function isPinnedServerUrl(url) {
  const origin = originOf(url ?? "");
  if (!origin) return false;
  for (const state of windows.values()) {
    if (state.origin === origin) return true;
  }
  return false;
}

/**
 * Pin (or unpin) a window to a server origin. Called when a window is
 * created onto a server URL, when the setup page connects it, and (with
 * null) when it returns to the setup page.
 *
 * @param {BrowserWindow} win
 * @param {string | null} origin Origin string from ``new URL(url).origin``,
 *   or null to unpin.
 */
function pinWindow(win, origin, attemptToKeep) {
  const state = windows.get(win);
  if (!state) return;
  if (state.origin !== origin) {
    if (connectionAttempts.get(win) !== attemptToKeep) abortConnectionAttempt(win);
    if (origin === null && usesBrowserAuth(state.origin)) databricksAuth?.rejectConnection(win);
    else databricksAuth?.detach(win);
    oidcAuth?.detach(win);
    state.authKind = null;
    // Leaving a server: this window's unread contribution goes with it.
    state.badgeCount = 0;
    updateBadge();
    // Destroy the window's embedded-browser views. They belong to sessions on
    // the origin we're leaving, and the navigation tears down the renderer
    // (setup page / new server) WITHOUT running BrowserPane's unmount detach —
    // so without this the native WebContentsView keeps painting over the new
    // page. Skip the initial pin (no prior origin: cold connect, nothing open).
    if (state.origin != null) {
      try {
        state.browserRegistry?.closeAll("server-changed");
      } catch {
        /* registry already torn down */
      }
    }
  }
  state.origin = origin;
  updateSignOutMenuItem();
}

/**
 * Record (or clear) the full server URL a window is connected to. The pinned
 * `origin` drops any path, but the host/server CLI commands need the exact URL
 * the user connected with (e.g. a Databricks ``…/omnigent`` mount), so the
 * window keeps both.
 *
 * @param {BrowserWindow} win
 * @param {string | null} serverUrl
 */
function setWindowServerUrl(win, serverUrl) {
  const state = windows.get(win);
  if (state) {
    if (state.serverUrl && arcaTarget(state.serverUrl) !== arcaTarget(serverUrl)) {
      // Same-origin workspace/mount switches bypass pinWindow's origin teardown.
      state.browserRegistry?.closeAll("server-changed");
    }
    state.serverUrl = serverUrl;
  }
}

/**
 * The URL a window's Arca host connects to: the one the user picked, even after
 * sign-in moved to another host, so one server keeps one Arca host.
 *
 * @param {Electron.BrowserWindow | null} win
 * @returns {string | null}
 */
function windowArcaServerUrl(win) {
  const state = win ? windows.get(win) : undefined;
  return state?.arcaServerUrl ?? state?.serverUrl ?? null;
}

/**
 * Record the version manifest of the server a window connected to (see
 * `fetchServerManifest` in src/url.js). Stored per-window because different
 * windows can be pinned to different servers — and therefore to servers of
 * different versions — at the same time.
 *
 * @param {Electron.BrowserWindow} win
 * @param {object} manifest A manifest from `fetchServerManifest`.
 */
function setWindowServerManifest(win, manifest) {
  const state = windows.get(win);
  if (state) state.serverManifest = manifest;
}

/**
 * The server manifest for a window, or the pre-manifest baseline when the
 * window has none yet (no connect has completed, or the server predates the
 * manifest route). Never null, so callers can read `.manifestVersion`
 * unconditionally and gate with `>=`.
 *
 * @param {Electron.BrowserWindow | null} win
 * @returns {object} A manifest-shaped object.
 */
function windowServerManifest(win) {
  const state = win ? windows.get(win) : undefined;
  return state?.serverManifest ?? PRE_MANIFEST_BASELINE;
}

/**
 * The full server URL of the window that sent an IPC event, or null. Used by
 * the host/server-management handlers to scope CLI commands to the window's
 * own server.
 *
 * @param {Electron.IpcMainInvokeEvent | Electron.IpcMainEvent} event
 * @returns {string | null}
 */
function senderServerUrl(event) {
  const win = BrowserWindow.fromWebContents(event.sender);
  return (win && windows.get(win)?.serverUrl) || null;
}

/**
 * Notify every pinned window that host/server status may have changed, so the
 * SPA re-reads it. This is a bare ping — NOT a poll: it fires only on real
 * events (a host child connecting or exiting, and after a control action), so
 * there is no periodic querying of the server. The renderer reads the actual
 * status on demand via the get-status handlers.
 */
function broadcastHostStatus() {
  for (const [win, state] of windows) {
    if (win.isDestroyed() || !state.origin || !state.serverUrl) continue;
    try {
      win.webContents.send("omnigent:host-status-changed");
    } catch {
      // Window torn down between the check and the send; ignore.
    }
  }
}

/**
 * True for a regular shell window. A panel (see createWindow's `role`) is tracked too, but
 * `activeWindow()` (and every command that targets through it), deep links, placement and the
 * Dock skip it. Only code that reads `BrowserWindow.getFocusedWindow()` itself sees a panel.
 *
 * @param {BrowserWindow | null | undefined} win
 */
function isMainWindow(win) {
  const state = win ? windows.get(win) : undefined;
  return state !== undefined && (state.role ?? "main") === "main";
}

/** Open main windows in creation order. */
function mainWindows() {
  return [...windows.keys()].filter((win) => !win.isDestroyed() && isMainWindow(win));
}

/**
 * The window an OS-menu / app-level action should target: the currently
 * focused main window, falling back to any open one (or null when none).
 * Per-window IPC (e.g. the setup page persisting a URL) instead resolves the
 * sender's own window via `BrowserWindow.fromWebContents`, not this.
 * @returns {BrowserWindow | null}
 */
function activeWindow() {
  const focused = BrowserWindow.getFocusedWindow();
  if (isMainWindow(focused)) return focused;
  return mainWindows()[0] ?? null;
}

/**
 * Effective version for development update checks and UI. Packaged builds
 * always use Electron's real app version.
 */
function configureDesktopVersion() {
  const override = !app.isPackaged
    ? process.env.OMNIGENT_DESKTOP_VERSION_OVERRIDE?.trim()
    : undefined;
  if (!override) return app.getVersion();

  try {
    // electron-updater stores a SemVer instance here and reads it when deciding
    // eligibility. Reuse its constructor so comparisons keep the expected type.
    const Version = autoUpdater.currentVersion.constructor;
    const version = new Version(override);
    autoUpdater.currentVersion = version;
    return version.version;
  } catch (err) {
    throw new Error(
      `OMNIGENT_DESKTOP_VERSION_OVERRIDE must be a valid semantic version (received ${JSON.stringify(override)})`,
      { cause: err },
    );
  }
}

const currentDesktopVersion = configureDesktopVersion();

// Desktop auto-update orchestration lives in its own module; the main process
// only composes it with its main-process dependencies and wires the four thin
// seams below (startup init, the Updates menu, the update IPC surface, and the
// before-quit install handoff). Dependencies passed here are function
// declarations (hoisted) or already-initialized bindings, so constructing at
// module load is safe — the module never calls into them until a seam fires.
const updater = createDesktopUpdater({
  app,
  BrowserWindow,
  ipcMain,
  dialog,
  nativeImage,
  autoUpdater,
  loadSettings,
  saveSettings,
  isPinnedOriginSender,
  pinnedOrigin,
  iconPath: ICON_PNG,
  getCurrentVersion: () => currentDesktopVersion,
  onInstallReadyChange: () => buildMenu(),
  // Dev builds use dev-app-update.yml, which mirrors the production HTTPS
  // endpoint; packaged builds always use their baked app-update.yml. Tying
  // this to !app.isPackaged — not an env var — ensures a packaged app can
  // never be redirected to a repository-local update configuration.
  forceDevUpdateConfig: !app.isPackaged,
  updatesEnabled: !app.isPackaged || !isDevBuild,
});

/** What each system-wide shortcut does, as its consent dialog names it. */
const GLOBAL_SHORTCUT_CONSENT = {
  show: { question: "show Omnigent", effect: "brings Omnigent to the front" },
  floatingComposer: { question: "open New Agent", effect: "opens the New Agent panel" },
};

/**
 * Native consent before a system-wide shortcut registers. The IPC gate only proves the
 * request came from the pinned server's page, not that the user asked for it.
 */
async function confirmGlobalShortcut(win, accelerator, id = "show") {
  const origin = win ? pinnedOrigin(win) : null;
  if (!origin) return false;
  let host = origin;
  try {
    host = new URL(origin).host;
  } catch {
    // Keep the full origin string if it doesn't parse.
  }
  const label = acceleratorLabel(accelerator, process.platform === "darwin");
  const icon = nativeImage.createFromPath(ICON_PNG);
  const { response } = await dialog.showMessageBox(win, {
    type: "question",
    icon: icon.isEmpty() ? undefined : icon,
    title: "Omnigent",
    message: `Use ${label} to ${GLOBAL_SHORTCUT_CONSENT[id].question} from any app?`,
    detail:
      `${host} wants to set a system-wide shortcut. While Omnigent is running, pressing ` +
      `${label} in any app ${GLOBAL_SHORTCUT_CONSENT[id].effect}.\n\nOnly allow servers you trust.`,
    buttons: ["Don't Allow", "Allow"],
    defaultId: 0,
    cancelId: 0,
    noLink: true,
  });
  return response === 1;
}

// The Quit menu item asks first, in a window's page; every other quit path
// calls app.quit().
const quitConfirmation = createQuitConfirmation({
  isMac: process.platform === "darwin",
  appName: () => app.name,
  loadSettings,
  saveSettings,
  runningWork: () => serverManager.runningWork(),
  ask: (detail) => {
    const win = quitPromptWindow();
    if (!win) return false;
    if (win.isMinimized()) win.restore();
    win.show();
    win.focus();
    sendDesktopCommand(win, "quit", { quitDetail: detail });
    return true;
  },
  quit: () => app.quit(),
});

// Settings → "Widen window when opening the right sidebar" (opt-in).
const rightSidebarWindow = createRightSidebarWindow({
  loadSettings,
  saveSettings,
  workAreaFor: (bounds) => screen.getDisplayMatching(bounds).workArea,
  animate: process.platform === "darwin",
});

// Main-window documents that can render the floating New Agent panel (see registerIpc).
const floatingComposerSupport = createFloatingComposerSupport();
// Launch messages a routed main window may send itself (see the open-in-main-window handler).
const floatingLaunchNotes = createFloatingLaunchNotes();

// "Show Omnigent from anywhere" (opt-in). macOS needs app-level activation to
// come forward from another app. The floating panel's ⇧⌘Space is held only while a
// page on macOS can render the panel.
const globalShortcuts = createGlobalShortcuts({
  globalShortcut,
  loadSettings,
  saveSettings,
  isMac: process.platform === "darwin",
  presses: {
    show: () => {
      const win = activeWindow();
      if (!win) {
        createWindow();
        return;
      }
      if (win.isMinimized()) win.restore();
      win.focus();
      if (process.platform === "darwin") app.focus({ steal: true });
    },
    floatingComposer: () => openFloatingComposerFromShortcut(),
  },
  active: {
    floatingComposer: () => process.platform === "darwin" && floatingComposerSupport.any(),
  },
});
const globalShowShortcut = globalShortcuts.show;

/** The shortcut a Settings call names, `show` when it names none; null for any other name. */
function settingsShortcut(id = "show") {
  // The panel's shortcut exists only where the panel does.
  if (id === "floatingComposer" && process.platform !== "darwin") return null;
  // A shortcut the consent dialog can't describe can't be offered.
  return Object.hasOwn(globalShortcuts, id) && Object.hasOwn(GLOBAL_SHORTCUT_CONSENT, id)
    ? globalShortcuts[id]
    : null;
}

/** Main windows, most recently focused first; a closed one drops out on the next focus. */
let mainWindowFocusOrder = [];
/** @type {ReturnType<typeof createFloatingComposerController> | null} */
let floatingComposerController = null;
// Set as the app starts quitting, so a panel's close stops hiding it and lets it go.
let appQuitting = false;

/** The floating panels' controller, built on first use. */
function floatingComposer() {
  floatingComposerController ??= createFloatingComposerController({
    getFocusedWindow: () => BrowserWindow.getFocusedWindow(),
    createPanel: (serverUrl) => {
      const panel = createWindow(undefined, {
        role: "panel",
        serverUrl,
        path: FLOATING_COMPOSER_PATH,
        windowOptions: floatingComposerWindowOptions(),
      });
      // A panel that leaves its page (a link, a redirect, its router) or loses its renderer closes
      // and is rebuilt on the next open: deferred out of the event, and never a newer panel.
      const leaveIfNotCurrent = () =>
        setTimeout(() => {
          if (!floatingComposerPanelIsCurrent(panel, serverUrl)) {
            floatingComposerController?.close(panel);
          }
        }, 0);
      panel.webContents.on("did-navigate", leaveIfNotCurrent);
      panel.webContents.on("render-process-gone", leaveIfNotCurrent);
      panel.webContents.on("did-navigate-in-page", (_event, _url, isMainFrame) => {
        if (isMainFrame !== false) leaveIfNotCurrent();
      });
      return panel;
    },
    screen,
    loadFrames: () => loadSettings()[FRAME_SETTINGS_KEY] ?? {},
    saveFrames: (frames) => {
      const settings = loadSettings();
      settings[FRAME_SETTINGS_KEY] = frames;
      saveSettings(settings);
    },
    isCurrent: floatingComposerPanelIsCurrent,
    quitting: () => appQuitting,
    present: (panel, show) =>
      fadeInFloatingComposer(panel, show, {
        reduceMotion: systemPreferences.getAnimationSettings?.().prefersReducedMotion === true,
        focused: () => BrowserWindow.getFocusedWindow() === panel,
      }),
  });
  return floatingComposerController;
}

// Builds the panel hidden once the app is quiet, so ⇧⌘Space shows a loaded page.
const floatingComposerPreloader = createFloatingComposerPreloader({
  target: floatingComposerPreloadTarget,
  preload: (serverUrl) => floatingComposer().preload(serverUrl),
});

/** The server whose panel to build ahead: the one ⇧⌘Space would open now, if it can open. */
function floatingComposerPreloadTarget() {
  if (process.platform !== "darwin" || appQuitting) return null;
  if (!globalShortcuts.floatingComposer.current().enabled) return null;
  return floatingComposerTarget({
    focused: null,
    panelServerUrl: () => null,
    mainWindowsByRecency: mainWindowsByRecency(mainWindowFocusOrder, mainWindows()),
    serverUrlOf: (win) => windows.get(win)?.serverUrl ?? null,
    supported: floatingComposerSupported,
  });
}

/** Each server's pending release of its panel built ahead; an announcement clears it. */
const floatingComposerReleases = new Map();

/** Whether a panel still shows the panel page of `serverUrl`, or is still loading it. */
function floatingComposerPanelIsCurrent(panel, serverUrl) {
  if (panel.isDestroyed() || panel.webContents.isCrashed()) return false;
  if (windows.get(panel)?.serverUrl !== serverUrl) return false;
  return panel.webContents.getURL() === "" || serverPageShown(panel) === "panel";
}

/** Whether `win`'s current document announced support for its own server. */
function floatingComposerSupported(win, serverUrl) {
  return !win.isDestroyed() && floatingComposerSupport.supports(win.webContents.id, serverUrl);
}

/** The server ⇧⌘Space opens the panel for, or null when it can't open. */
function floatingComposerServerUrl() {
  return floatingComposerTarget({
    focused: BrowserWindow.getFocusedWindow(),
    panelServerUrl: (win) => floatingComposerController?.serverUrlFor(win) ?? null,
    mainWindowsByRecency: mainWindowsByRecency(mainWindowFocusOrder, mainWindows()),
    serverUrlOf: (win) => windows.get(win)?.serverUrl ?? null,
    supported: floatingComposerSupported,
  });
}

/** ⇧⌘Space: the panel for the most recent server, else Omnigent comes forward. */
function openFloatingComposerFromShortcut() {
  // The press builds the panel itself if it isn't there yet.
  floatingComposerPreloader.cancel();
  // A panel the user has open takes the press, so it never falls through to raising a window.
  const serverUrl = floatingComposerController?.openServerUrl() ?? floatingComposerServerUrl();
  if (serverUrl !== null) {
    floatingComposer().show(serverUrl);
    return;
  }
  // The window the panel would have opened over, by the same recency.
  const win = mainWindowsByRecency(mainWindowFocusOrder, mainWindows())[0];
  if (win) focusAndRestore(win);
  else createWindow();
  app.focus({ steal: true });
}

/**
 * Which page of its own server a window's top document shows now (see serverPageOf).
 *
 * @param {BrowserWindow} win
 * @returns {"panel" | "app" | "sign-in" | null}
 */
function serverPageShown(win) {
  if (win.isDestroyed()) return null;
  return serverPageOf(win.webContents.getURL(), windows.get(win)?.serverUrl);
}

/**
 * The window a panel route for `serverUrl` goes to: the most recent one showing its app.
 *
 * @param {string | null | undefined} serverUrl
 * @returns {BrowserWindow | undefined}
 */
function appWindowOfServer(serverUrl) {
  return mainWindowsByRecency(mainWindowFocusOrder, mainWindows()).find(
    (win) => windows.get(win)?.serverUrl === serverUrl && serverPageShown(win) === "app",
  );
}

/**
 * Signing out of a server, however it started, lands its windows on its sign-in page. The
 * server's panel holds the signed-out account's draft, so it closes then.
 *
 * @param {BrowserWindow} win A main window, watched for as long as it lives.
 */
function closePanelsOnSignIn(win) {
  win.webContents.on("did-navigate", () => {
    if (serverPageShown(win) !== "sign-in") return;
    const serverUrl = windows.get(win)?.serverUrl;
    floatingComposerController?.closePanels((candidate) => candidate === serverUrl);
  });
}

/** Re-applies ⇧⌘Space after the pages that support the panel changed. */
function applyFloatingComposerShortcut() {
  // Windows going away as the app quits must not register a chord on the way out.
  if (appQuitting) return;
  globalShortcuts.floatingComposer.apply();
  // A chord it let go of may be the one the other shortcut couldn't take.
  if (globalShowShortcut.current().error) globalShowShortcut.apply();
}

// Shell-owned About window: available from the native application menu even
// while the parent is on setup or an external sign-in page.
const aboutWindow = createAboutWindow({
  BrowserWindow,
  ipcMain,
  nativeTheme,
  updater,
  getDesktopVersion: () => currentDesktopVersion,
  getAppIconDataUrl: () =>
    resolveAppIconDataUrl({
      app,
      nativeImage,
      fallbackIconPath: ICON_PNG,
    }),
  getCliStatus: () => omnigentCli.getCliStatus(loadSettings().omnigent_path),
  onDesktopDownloadStarted: (parent) => updateOverlay.suppress(parent),
  onClosed: (parent) => updateOverlay.unsuppress(parent),
  aboutPage: ABOUT_PAGE,
  preloadPath: path.join(__dirname, "about_preload.js"),
});

/** Shell-owned editor for the Debug menu's custom request headers. */
const customRequestHeadersWindow = createCustomRequestHeadersWindow({
  BrowserWindow,
  ipcMain,
  nativeTheme,
  getHeaders: () => savedCustomRequestHeaders(loadSettings().custom_request_headers),
  saveHeaders: (headers) => {
    // Strict: an unreadable settings file fails the save instead of being overwritten.
    const settings = loadSettings({ strict: true });
    if (headers.length > 0) settings.custom_request_headers = headers;
    else delete settings.custom_request_headers;
    saveSettings(settings);
    cachedCustomRequestHeaders = null;
    buildMenu();
  },
  isEnabled: developerModeEnabled,
  editorPage: CUSTOM_REQUEST_HEADERS_PAGE,
  preloadPath: path.join(__dirname, "custom_request_headers_preload.js"),
});

const connectionLoading = createConnectionLoading({ BrowserWindow });

/**
 * The shell's connection indicator, over main windows only. It's a window of its own that shows
 * even while its parent is hidden, and a panel loads hidden and shows once its page is ready.
 */
function showConnectionLoading(win, attempt, label) {
  if (isMainWindow(win)) connectionLoading.show(win, attempt, label);
}

// Shell-owned update toast: renders the reused web UpdateBanner in a transparent
// corner window so it shows even against servers running old omnigent web.
const updateOverlay = createUpdateOverlay({
  BrowserWindow,
  ipcMain,
  nativeTheme,
  updater,
  openAbout: (parent) => aboutWindow.open(parent),
  overlayPage: UPDATE_OVERLAY_PAGE,
  preloadPath: path.join(__dirname, "update_overlay_preload.js"),
});

// Shell-owned "return to your server?" banner: offered when a window has sat
// on a foreign page (e.g. an SSO login) instead of its pinned server — see
// away_banner.js. Like the update overlay it ships with the desktop app so it
// works against any server bundle (and against foreign pages, which get an
// inert bridge).
const returnBanner = createReturnBanner({
  BrowserWindow,
  ipcMain,
  bannerPage: path.join(__dirname, "..", "return-banner", "index.html"),
  preloadPath: path.join(__dirname, "return_banner_preload.js"),
  onGoBack: (win) => awayWatches.get(win)?.reset(),
});

// Shell-owned "Reconnecting to Databricks…" overlay over the window's page while
// silent reconnects run; Cancel ends them on the setup page.
const reconnectOverlay = createReconnectOverlay({
  WebContentsView,
  ipcMain,
  overlayPage: path.join(__dirname, "..", "reconnect-overlay", "index.html"),
  preloadPath: path.join(__dirname, "reconnect_overlay_preload.js"),
  onCancel: (win) => stopReconnect(win),
});

const browserPermissionStore = createBrowserPermissionStore({ loadSettings, saveSettings });
const browserPermissionPrompt = createBrowserPermissionPrompt({
  BrowserWindow,
  ipcMain,
  promptPage: path.join(__dirname, "..", "browser-permission", "index.html"),
  preloadPath: path.join(__dirname, "browser_permission_preload.js"),
});

/** Per-window away-watch handles (win → {reset, dispose}); see away_banner.js. */
const awayWatches = new Map();

// ---------------------------------------------------------------------------
// Persisted settings (the saved server URL and the recently-connected server
// list), stored as JSON in the per-user app data dir (Electron's `userData`
// path).
// ---------------------------------------------------------------------------

function settingsPath() {
  return path.join(app.getPath("userData"), "settings.json");
}

function loadSettings({ strict = false } = {}) {
  try {
    const settings = JSON.parse(fs.readFileSync(settingsPath(), "utf8"));
    if (strict && (!settings || typeof settings !== "object" || Array.isArray(settings))) {
      throw new Error("Desktop settings must be a JSON object.");
    }
    return settings;
  } catch (error) {
    if (strict && error.code !== "ENOENT") throw error;
    // Missing/corrupt file → empty settings (first launch).
    return {};
  }
}

function saveSettings(settings) {
  fs.mkdirSync(app.getPath("userData"), { recursive: true });
  fs.writeFileSync(settingsPath(), JSON.stringify(settings, null, 2), "utf8");
}

/**
 * Resolve the `omnigent` CLI binary path from the user's configured override
 * (``settings.omnigent_path``) plus the standard locations, or null when none
 * is usable. Re-resolved on each call so a freshly-configured path takes
 * effect without a restart.
 *
 * @returns {string | null}
 */
/**
 * Cached CLI resolution: { configuredPath, path }. Resolving runs `command -v`
 * (a subprocess), so we memoize the found path and only re-probe when the
 * configured override changes or the cached binary is no longer executable —
 * avoiding a shell-out on every status/control call.
 */
let cachedCli = null;

function resolvedCliPath() {
  const configured = loadSettings().omnigent_path ?? null;
  if (
    cachedCli &&
    cachedCli.configuredPath === configured &&
    cachedCli.path &&
    omnigentCli.isExecutableFile(cachedCli.path)
  ) {
    return cachedCli.path;
  }
  const resolved = omnigentCli.resolveCliPath(configured);
  cachedCli = { configuredPath: configured, path: resolved ? resolved.path : null };
  return cachedCli.path;
}

/**
 * What to tell the user when hostCliCommand(serverUrl) found no launcher.
 *
 * @param {string} serverUrl
 * @returns {string}
 */
function missingHostCliError(serverUrl) {
  const { errorMessage, errorAction } = missingHostCliErrorParts(serverUrl);
  return `${errorMessage} ${errorAction}`;
}

/** @param {string} serverUrl */
function missingHostCliErrorParts(serverUrl) {
  return databricksInternalFeaturesEnabled() && isDatabricksManagedServerUrl(serverUrl)
    ? {
        errorMessage: "The isaac CLI was not found.",
        errorAction: "Install it before connecting this machine.",
      }
    : {
        errorMessage: "The omnigent CLI was not found.",
        errorAction: "Install it or set its path.",
      };
}

/**
 * The server URL a setup-page connect targets: a managed choice exactly as
 * configured (it may name a workspace mount), else normalized; workspace roots
 * then expand to their mount. Throws on an invalid URL.
 *
 * @param {string} url
 * @param {{ signal?: AbortSignal }} [options]
 * @returns {Promise<string>}
 */
function resolveConnectTarget(url, options) {
  const managedTarget = managedServerUrls().find((candidate) => candidate === url);
  return expandDatabricksWorkspaceUrl(managedTarget ?? normalizeUrl(url), options);
}

/**
 * Persist the runner connected during onboarding for `serverUrl`'s origin, for
 * the server page to take once (omnigent:take-onboarding-runner).
 *
 * @param {string} serverUrl
 * @param {"local" | "remote"} runner
 */
function rememberOnboardingRunner(serverUrl, runner) {
  const origin = originOf(serverUrl);
  if (!origin) return;
  const settings = loadSettings();
  settings.onboarding_runner = { origin, runner, at: Date.now() };
  saveSettings(settings);
}

/** How long a recorded onboarding runner waits for its server page to take it. */
const ONBOARDING_RUNNER_TTL_MS = 10 * 60 * 1000;

/**
 * CLI command for desktop host enrollment on `serverUrl`. Managed
 * windows use `isaac omni` behind the same effective gate as Arca (managed
 * features flag + managed HTTPS server); every other window keeps the configured
 * or auto-detected Omnigent CLI. Returns null when the selected launcher is
 * unavailable.
 *
 * @param {string | null | undefined} serverUrl
 * @returns {string | {
 *   executable: string,
 *   prefixArgs: string[],
 *   displayName: string,
 * } | null}
 */
function hostCliCommand(serverUrl) {
  const useIsaac = databricksInternalFeaturesEnabled() && isDatabricksManagedServerUrl(serverUrl);
  if (!useIsaac) return resolvedCliPath();
  const isaacPath = isaac.resolveIsaacPath();
  if (!isaacPath) return null;
  return { executable: isaacPath, prefixArgs: ["omni"], displayName: "isaac omni" };
}

/**
 * Validate `configuredPath` as a runnable CLI and persist it as the override
 * when it checks out; an empty string clears the override (revert to PATH /
 * candidates). A typo is NOT saved (so it can't mask a working PATH lookup).
 * Returns the resulting CLI status plus whether the path was accepted. Shared
 * by the setup page (free-text) and the in-app picker.
 *
 * @param {string} configuredPath
 * @returns {Promise<Record<string, unknown> & { accepted: boolean }>}
 */
async function applyCliPath(configuredPath) {
  const trimmed = String(configuredPath ?? "").trim();
  const status = await omnigentCli.getCliStatus(trimmed || null);
  const accepted = status.installed && status.source === "configured";
  if (accepted) {
    const settings = loadSettings();
    settings.omnigent_path = trimmed;
    saveSettings(settings);
  } else if (trimmed === "") {
    const settings = loadSettings();
    delete settings.omnigent_path;
    saveSettings(settings);
  }
  return { ...status, accepted };
}

/**
 * Clear any saved CLI-path override so resolution falls back to PATH and the
 * well-known install locations, then report the freshly-resolved status.
 *
 * @returns {Promise<Record<string, unknown>>}
 */
async function clearCliPath() {
  const settings = loadSettings();
  delete settings.omnigent_path;
  saveSettings(settings);
  return omnigentCli.getCliStatus(null);
}

/** Maximum number of entries kept in the persisted recent-servers list. */
const MAX_RECENT_SERVERS = 5;

/**
 * Record a successfully-connected server URL at the head of the persisted
 * recent-servers list: most recent first, deduplicated, capped at
 * MAX_RECENT_SERVERS. Mutates `settings` in place; the caller saves it.
 *
 * @param {Record<string, unknown>} settings Settings object from
 *   loadSettings().
 * @param {string} url Normalized server URL from normalizeUrl(),
 *   e.g. ``"http://localhost:8000/"``.
 */
function rememberRecentServer(settings, url) {
  // Tolerate a hand-edited/corrupt settings.json (non-array, junk entries)
  // by rebuilding the list from whatever string entries survive.
  const existing = Array.isArray(settings.recent_servers) ? settings.recent_servers : [];
  settings.recent_servers = [
    url,
    ...existing.filter((u) => typeof u === "string" && u !== url),
  ].slice(0, MAX_RECENT_SERVERS);
  // A server that fell off the list takes its saved name with it.
  if (settings.server_names !== undefined) {
    const listed = new Set(settings.recent_servers.map(originOf));
    settings.server_names = Object.fromEntries(
      Object.entries(storedServerNames(settings)).filter(([origin]) => listed.has(origin)),
    );
  }
}

/**
 * Display names servers give themselves in their manifest (`server_name`),
 * persisted per origin as settings.server_names so lists can show them without
 * reconnecting. Display only: a server can call itself anything, so trust
 * prompts always show the host.
 *
 * @param {Record<string, unknown>} settings Settings object from loadSettings().
 * @returns {Record<string, string>} origin → name
 */
function storedServerNames(settings) {
  const raw = settings.server_names;
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return {};
  return Object.fromEntries(
    Object.entries(raw).flatMap(([origin, name]) => {
      const clean = sanitizeServerName(name);
      return originOf(origin) === origin && clean ? [[origin, clean]] : [];
    }),
  );
}

/** Record (or clear) the name a server's manifest gives it. */
function rememberServerName(serverUrl, rawName) {
  const origin = originOf(serverUrl);
  if (!origin) return;
  const name = sanitizeServerName(rawName);
  const settings = loadSettings();
  const names = storedServerNames(settings);
  if ((names[origin] ?? null) === (name ?? null)) return;
  if (name) names[origin] = name;
  else Reflect.deleteProperty(names, origin);
  settings.server_names = names;
  saveSettings(settings);
}

/**
 * The name to show for a server outside trust prompts: the organization's
 * managed name, else the server's own beside its host, else its host.
 *
 * @param {string} serverUrl
 * @param {string | null} [serverName] A name just read from the server's
 *   manifest, used ahead of the saved one (which a failed connect never saves).
 * @returns {string}
 */
function serverDisplayName(serverUrl, serverName = null) {
  const origin = originOf(serverUrl);
  if (!origin) return String(serverUrl);
  const host = new URL(serverUrl).host;
  const managed = Object.entries(managedServerNames()).find(([url]) => originOf(url) === origin);
  if (managed) return managed[1];
  const own = sanitizeServerName(serverName) ?? storedServerNames(loadSettings())[origin];
  // The server chose its own name, so the host stays visible beside it.
  return own ? `${own} (${host})` : host;
}

/**
 * Recents as the setup page lists them: normalized, a workspace host shown as
 * the URL the user picked when sign-in moved to it, and without servers the
 * organization provides. Connecting from the setup page always signs in
 * afresh, so the picked URL reaches the same workspace.
 *
 * @param {Record<string, unknown>} settings Settings object from loadSettings().
 * @returns {string[]}
 */
function setupPageRecents(settings) {
  const labels = parseServerLabels(settings.server_labels);
  const managed = managedServerUrls();
  const managedServers = new Set(normalizeRecentServers(managed));
  return normalizeRecentServers(
    normalizeRecentServers(settings.recent_servers).flatMap((url) => {
      const label = serverLabel(labels, url);
      const unmanaged = excludingManagedServers([url], managed);
      if (label === null || unmanaged.length === 0) return unmanaged;
      // Folded into the organization's server only when it's that same server.
      return managedServers.has(normalizeRecentServers([label])[0]) ? [] : [label];
    }),
  );
}

// ---------------------------------------------------------------------------
// Window + navigation
// ---------------------------------------------------------------------------

/** Debounce delay for persisting window bounds while dragging/resizing. */
const SAVE_BOUNDS_DEBOUNCE_MS = 500;

/** Offset applied when a new window would exactly cover an existing one. */
const CASCADE_OFFSET_PX = 24;

/**
 * Read the persisted window bounds from settings, or null when none are
 * saved, the entry is malformed (hand-edited settings.json), or the saved
 * position no longer intersects any connected display's work area (e.g.
 * the monitor it was on has been unplugged) — restoring those would put
 * the window somewhere invisible.
 *
 * @returns {{x: number, y: number, width: number, height: number,
 *   maximized: boolean} | null}
 */
function loadSavedWindowBounds() {
  const saved = loadSettings().window_bounds;
  if (
    !saved ||
    typeof saved.x !== "number" ||
    typeof saved.y !== "number" ||
    typeof saved.width !== "number" ||
    typeof saved.height !== "number"
  ) {
    return null;
  }
  // getDisplayMatching returns the display with the largest overlap; if
  // even that one doesn't intersect the saved rect, the rect is off-screen.
  const area = screen.getDisplayMatching(saved).workArea;
  const intersects =
    saved.x < area.x + area.width &&
    saved.x + saved.width > area.x &&
    saved.y < area.y + area.height &&
    saved.y + saved.height > area.y;
  if (!intersects) return null;
  return {
    x: saved.x,
    y: saved.y,
    width: saved.width,
    height: saved.height,
    maximized: saved.maximized === true,
  };
}

/**
 * Persist a window's bounds to settings so the next launch reopens where
 * the user left it. Saves debounced on move/resize (those events fire
 * continuously during a drag) and once more on close. Stores
 * `getNormalBounds()` — the pre-maximize rect — plus a `maximized` flag,
 * so un-maximizing after a restore returns to a sane size. Last writer
 * wins across windows: the most recently moved/closed window's bounds are
 * what the next launch restores.
 *
 * @param {BrowserWindow} win The shell window to track.
 */
function trackWindowBounds(win) {
  /** @type {NodeJS.Timeout | null} */
  let timer = null;
  const persist = () => {
    if (win.isDestroyed()) return;
    const settings = loadSettings();
    settings.window_bounds = { ...win.getNormalBounds(), maximized: win.isMaximized() };
    saveSettings(settings);
  };
  const debounced = () => {
    if (timer) clearTimeout(timer);
    timer = setTimeout(persist, SAVE_BOUNDS_DEBOUNCE_MS);
  };
  win.on("resize", debounced);
  win.on("move", debounced);
  win.on("close", () => {
    if (timer) clearTimeout(timer);
    persist();
  });
}

/**
 * Nudge a freshly-created window down-right while it sits (nearly) exactly
 * on top of another open window, so restored bounds and New Window don't
 * stack windows invisibly on one spot.
 *
 * @param {BrowserWindow} win The window to (possibly) reposition.
 */
function cascadeIfCovering(win) {
  const isCovering = () => {
    const [x, y] = win.getPosition();
    for (const other of mainWindows()) {
      if (other === win) continue;
      const [ox, oy] = other.getPosition();
      if (Math.abs(ox - x) < CASCADE_OFFSET_PX && Math.abs(oy - y) < CASCADE_OFFSET_PX) {
        return true;
      }
    }
    return false;
  };
  // Bounded by the number of open windows, so this always terminates.
  let shifts = mainWindows().length;
  while (shifts-- > 0 && isCovering()) {
    const [x, y] = win.getPosition();
    win.setPosition(x + CASCADE_OFFSET_PX, y + CASCADE_OFFSET_PX);
  }
}

/**
 * Harden an OAuth popup the window-open policy allowed (popupPolicy.js).
 * The popup deliberately keeps `window.opener` and the opener's session —
 * that IS the handshake — so hardening covers what a chromeless window
 * lacks: the title always leads with the CURRENT host (the page controls
 * document.title, never the prefix; an app-drawn URL strip is the planned
 * upgrade), and window.open from the child leaves the shell — no popup
 * chains, and no consent dialog for non-web schemes since a third-party
 * page has no pinned-origin trust to anchor one. Tracked in `oauthPopups`
 * (localhost trust only), never in `windows`.
 *
 * @param {BrowserWindow} child The freshly created popup window.
 */
function hardenOauthPopup(child) {
  oauthPopups.add(child);
  child.on("closed", () => oauthPopups.delete(child));
  const stampTitle = () => {
    if (child.isDestroyed()) return;
    let host = "";
    try {
      host = new URL(child.webContents.getURL()).host;
    } catch {
      // about:blank / early lifecycle — no host to show yet.
    }
    const pageTitle = child.webContents.getTitle();
    child.setTitle(host ? (pageTitle ? `${host} — ${pageTitle}` : host) : pageTitle || "Sign in");
  };
  child.webContents.on("page-title-updated", (event) => {
    event.preventDefault(); // keep the host prefix; we compose the title
    stampTitle();
  });
  child.webContents.on("did-navigate", stampTitle);
  stampTitle();
  child.webContents.setWindowOpenHandler(({ url }) => {
    let scheme = null;
    try {
      scheme = new URL(url).protocol;
    } catch {
      // Unparseable URL from page content — nothing safe to open.
    }
    if (scheme && WEB_SCHEMES.has(scheme)) {
      void shell.openExternal(url);
    }
    return { action: "deny" };
  });
}

/**
 * Join a basename-less SPA path (e.g. ``/c/conv_abc``) onto a server URL that
 * may carry a workspace mount (e.g. ``https://host/omnigent/``). The path is
 * an ABSOLUTE in-app route, but it lives UNDER the server's mount —
 * ``new URL("/c/x", serverUrl)`` would resolve against the ORIGIN and drop
 * ``/omnigent`` — so we string-concatenate: strip the server URL's trailing
 * slash, append the path. The SPA's react-router basename then matches
 * ``${mount}/c/:id``. Shared by createWindow (cold open) and loadServerUrl
 * (re-pointing an existing window) so the mount-aware join is in one place.
 *
 * @param {string} serverUrl A normalized server URL (origin or origin+mount).
 * @param {string} routePath An absolute in-app path beginning with ``/``.
 * @returns {string}
 */
function resolveServerPath(serverUrl, routePath) {
  return serverUrl.replace(/\/+$/, "") + (routePath.startsWith("/") ? routePath : "/" + routePath);
}

/**
 * Pin an existing window to a server origin and load a (optionally
 * path-suffixed) URL. Shared by the deep-link reuse/reload paths so the
 * pin + identity + load sequence isn't duplicated. ``serverUrl`` is stored as
 * the window's CLEAN server identity (no conversation path); ``path`` is joined
 * onto it only for the load URL (see resolveServerPath).
 *
 * @param {BrowserWindow} win
 * @param {string} requestedServerUrl Clean server URL (origin or origin+mount).
 * @param {string} [routePath] Optional basename-less in-app path (e.g. ``/c/<id>``).
 * @param {{ interactive?: boolean, loadUrl?: string, attempt?: ReturnType<typeof beginConnectionAttempt> }} [options]
 * @returns {Promise<string>} Resolved server URL after authentication and loading.
 */
async function loadServerUrl(
  win,
  requestedServerUrl,
  routePath,
  { interactive = false, loadUrl, attempt = beginConnectionAttempt(win) } = {},
) {
  const signal = attempt.controller.signal;
  let serverUrl = requestedServerUrl;
  const current = () =>
    !signal.aborted && !win.isDestroyed() && connectionAttempts.get(win) === attempt;
  const assertCurrent = () => {
    signal.throwIfAborted();
    if (!current()) throw Object.assign(new Error("Connection superseded"), { name: "AbortError" });
  };
  try {
    assertCurrent();
    diagnostics.record("connection_start", { origin: originOf(serverUrl), interactive });
    databricksAuth?.reset(win);
    oidcAuth?.detach(win);
    pinWindow(win, originOf(serverUrl), attempt);
    setWindowServerUrl(win, serverUrl);
    const windowState = windows.get(win);
    if (windowState) {
      windowState.authKind = null;
      // An explicit connect targets what was typed; a restore or switch lands on
      // the workspace host and maps back to the URL picked for it.
      windowState.arcaServerUrl =
        (!interactive &&
          serverLabel(parseServerLabels(loadSettings().server_labels), requestedServerUrl)) ||
        requestedServerUrl;
    }
    let target = loadUrl ?? (routePath ? resolveServerPath(serverUrl, routePath) : serverUrl);
    let manifest = null;
    if (usesBrowserAuth(serverUrl)) {
      diagnostics.record("auth_mode", { origin: originOf(serverUrl), phase: "databricks" });
      reportConnectionProgress(win, attempt, "authenticating");
      const auth = getDatabricksAuth();
      win.webContents.stop();
      // The reconnect overlay already says what's happening.
      if (!isSetupPageUrl(win.webContents.getURL()) && !reconnectOverlay.isShown(win)) {
        showConnectionLoading(win, attempt, "Signing in…");
      }
      try {
        const entered = new URL(serverUrl);
        const signingOut = databricksSignOuts.get(entered.origin);
        if (signingOut) {
          await signingOut.catch(() => {});
          assertCurrent();
        }
        // An account URL naming a workspace this app signed in to: Connect reuses that
        // workspace's stored credentials instead of reopening the browser.
        const storedOrigin =
          (interactive &&
            labeledWorkspace(parseServerLabels(loadSettings().server_labels), serverUrl)) ||
          entered.origin;
        // Kept until a browser sign-in succeeds, so a cancelled one doesn't reuse rejected credentials.
        const browserSignIn =
          interactive &&
          (databricksBrowserSignInRequired.has(entered.origin) ||
            databricksBrowserSignInRequired.has(storedOrigin));
        const resolvedOrigin = await ensureDatabricksSession(
          session.defaultSession,
          entered.origin,
          {
            interactive,
            useStoredCredentials: !browserSignIn,
            storedOrigin,
            signal,
            workspaceId: entered.searchParams.get("o") || undefined,
            pickWorkspace: (workspaces) =>
              current() ? pickWorkspaceForBridge(win, workspaces, { signal }) : null,
          },
        );
        if (browserSignIn) {
          databricksBrowserSignInRequired.delete(entered.origin);
          databricksBrowserSignInRequired.delete(storedOrigin);
        }
        assertCurrent();
        if (resolvedOrigin !== entered.origin) {
          serverUrl = databricksWorkspaceUiUrl(resolvedOrigin);
          target = serverUrl;
          pinWindow(win, resolvedOrigin, attempt);
          setWindowServerUrl(win, serverUrl);
          const settings = loadSettings();
          if (interactive && !windows.get(win)?.ephemeral) settings.server_url = serverUrl;
          // The onboarding runner was recorded for the entered host; hand it to this one.
          if (settings.onboarding_runner?.origin === entered.origin) {
            settings.onboarding_runner.origin = resolvedOrigin;
          }
          saveSettings(settings);
        }
        await auth.attach(win, serverUrl, target);
      } catch (error) {
        if (current()) {
          if (error.name === "AbortError") {
            pinWindow(win, null);
            setWindowServerUrl(win, null);
          } else {
            // The account URL's workspace was unreachable: reconnect to that workspace.
            const workspaceUrl = error.storedOrigin && databricksWorkspaceUiUrl(error.storedOrigin);
            showDatabricksAuthRequired(win, workspaceUrl || serverUrl, error, {
              returnUrl: workspaceUrl || target,
              interactive,
            });
          }
        }
        throw error;
      }
    } else if (!isDatabricksManagedServerUrl(serverUrl)) {
      // The manifest says how this server signs in, so read it before loading.
      // Databricks hosts keep their URL-based detection above (no manifest).
      manifest = await fetchServerManifest(serverUrl, { signal });
      assertCurrent();
      const cookieName = oidcSessionCookie(serverUrl, manifest, windowState?.ephemeral);
      if (cookieName) {
        diagnostics.record("auth_mode", { origin: originOf(serverUrl), phase: "oidc" });
        if (windowState) {
          windowState.authKind = "oidc";
          windowState.oidcCookie = cookieName;
        }
        updateSignOutMenuItem();
        if (!isSetupPageUrl(win.webContents.getURL())) {
          showConnectionLoading(win, attempt, "Signing in…");
        }
        const auth = getOidcAuth();
        try {
          const outcome = await auth.ensureSession(serverUrl, cookieName, {
            interactive,
            signal,
            onBrowserSignIn: () => reportConnectionProgress(win, attempt, "authenticating"),
          });
          assertCurrent();
          if (outcome === "signed-in") focusAfterBrowserSignIn(win);
          auth.attach(win, { serverUrl, cookieName, loadUrl: target });
          updateSignOutMenuItem();
          if (!windowState?.ephemeral) rememberOidcServer(serverUrl, cookieName);
        } catch (error) {
          if (current()) {
            if (error.name === "AbortError") {
              pinWindow(win, null);
              setWindowServerUrl(win, null);
            } else showOidcAuthRequired(win, serverUrl, error, manifest.serverName);
          }
          throw error;
        }
      }
    }
    assertCurrent();
    reportConnectionProgress(win, attempt, "connecting");
    if (manifest) {
      setWindowServerManifest(win, manifest);
    } else {
      setWindowServerManifest(win, PRE_MANIFEST_BASELINE);
      void fetchServerManifest(serverUrl).then((nextManifest) => {
        if (current()) setWindowServerManifest(win, nextManifest);
      });
    }
    if (!reconnectOverlay.isShown(win)) showConnectionLoading(win, attempt, "Opening Omnigent…");
    await loadServerDocument(win, target, signal);
    assertCurrent();
    diagnostics.record("connection_result", { origin: originOf(serverUrl), outcome: "loaded" });
    // Loaded: any reconnect this window was waiting on is over.
    cancelReconnect(win);
    // Only a manifest that was actually read can say the name went away.
    if (manifest?.manifestVersion >= 1 && !windowState?.ephemeral) {
      rememberServerName(serverUrl, manifest.serverName);
    }
    const arcaServerUrl = windowArcaServerUrl(win);
    void refreshArcaBinary().then(() => arcaAutoConnect.ensure(arcaServerUrl));
    return serverUrl;
  } catch (error) {
    diagnostics.record("connection_result", {
      origin: originOf(serverUrl),
      outcome: error?.name === "AbortError" ? "cancelled" : "failed",
      code: error?.code ?? error?.errorCode,
      status: error?.status,
    });
    throw error;
  } finally {
    connectionLoading.hide(win, attempt);
    attempt.pending = false;
  }
}

/**
 * Load the server document, failing it as ERR_TIMED_OUT when no response commits
 * within serverResponseTimeoutMs. A committed page is never aborted, however slow.
 *
 * @param {BrowserWindow} win
 * @param {string} target
 * @param {AbortSignal} signal Aborted when a newer attempt or the setup page takes the window.
 */
function loadServerDocument(win, target, signal) {
  const contents = win.webContents;
  let timer;
  let awaitingResponse = true;
  const settle = () => {
    awaitingResponse = false;
    clearTimeout(timer);
  };
  const failed = (_event, _code, _description, _url, isMainFrame) => {
    if (isMainFrame) settle();
  };
  let abandon;
  const stopped = new Promise((_resolve, reject) => {
    // Stop a stale load at once so a late response can't commit under the newer attempt.
    abandon = () => {
      if (!awaitingResponse) return;
      settle();
      reject(signal.reason);
      if (!win.isDestroyed()) contents.stop();
    };
    timer = setTimeout(() => {
      settle();
      const message = `ERR_TIMED_OUT (${ERR_TIMED_OUT}) loading '${target}'`;
      reject(Object.assign(new Error(message), { code: "ERR_TIMED_OUT", errno: ERR_TIMED_OUT }));
      contents.stop();
      handleServerLoadFailure(win, ERR_TIMED_OUT, "ERR_TIMED_OUT", target);
    }, serverResponseTimeoutMs);
  });
  // Prepended so the load settles before the window's fallbacks return to setup.
  contents.prependListener("did-navigate", settle);
  contents.prependListener("did-fail-load", failed);
  signal.addEventListener("abort", abandon, { once: true });
  return Promise.race([win.loadURL(target), stopped]).finally(() => {
    settle();
    contents.removeListener("did-navigate", settle);
    contents.removeListener("did-fail-load", failed);
    signal.removeEventListener("abort", abandon);
  });
}

/**
 * Detach the window's embedded-browser view whenever the shell's main frame
 * commits a new document (`did-navigate`: a reload, the session-expiry
 * reload's login-page redirect, an SSO hop). The committing navigation tears
 * down the SPA renderer WITHOUT running BrowserPane's unmount detach, so the
 * native WebContentsView would keep painting over the new page — the
 * workspace sign-in page, and the app again after re-login. Detach, not
 * destroy: the views stay alive for their agents, and a re-mounted pane
 * re-attaches via browser-set-active. Same-document navigations don't emit
 * `did-navigate`, so normal SPA routing never trips this.
 *
 * @param {BrowserWindow} win
 */
function registerBrowserViewDetachOnNavigate(win) {
  win.webContents.on("did-navigate", () => {
    try {
      windows.get(win)?.browserRegistry?.setActive?.(null);
    } catch {
      /* registry already torn down */
    }
  });
}

/**
 * Show a main-frame server-load failure: reconnect behind the overlay or return to setup.
 *
 * @param {BrowserWindow} win
 * @param {number} errorCode Chromium net error code.
 * @param {string} errorDescription
 * @param {string} validatedURL
 */
function handleServerLoadFailure(win, errorCode, errorDescription, validatedURL) {
  // A failure report for a URL the window is no longer pinned to (the
  // window was re-pointed while the failing load was in flight) must
  // not yank the window off its new destination.
  const failedOrigin = originOf(validatedURL ?? "");
  if (failedOrigin !== windows.get(win)?.origin) return;
  diagnostics.record("navigation_failed", {
    origin: failedOrigin,
    code: `net_${Math.abs(errorCode)}`,
  });
  let error = `${errorDescription || "load failed"} (${errorCode})`;
  const serverUrl = windows.get(win)?.serverUrl;
  const reconnectable =
    Boolean(serverUrl) &&
    UNREACHABLE_NET_ERRORS.has(errorCode) &&
    usesBrowserAuth(pinnedOrigin(win));
  // Prefill setup with the server origin the user connects to, not the deep route
  // that failed; workspace reconnects keep the mounted server URL.
  let url = failedOrigin ? failedOrigin + "/" : (validatedURL ?? "");
  if (reconnectable) {
    console.warn("[omnigent] databricks auth: page load failed", {
      origin: failedOrigin,
      errorCode,
    });
    error = unreachableMessage(validatedURL);
    url = serverUrl;
    // The error page underneath is no longer trusted or allowed to navigate.
    databricksAuth?.rejectConnection(win);
    pinWindow(win, null);
    // DNS/VPN may still be reconnecting right after wake: retry behind the overlay.
    const hint = reconnectingHint(validatedURL);
    const options = { hint, finalMessage: error, network: true };
    if (scheduleReconnect(win, serverUrl, validatedURL, options)) return;
  }
  showConnectFailure(win, url, error);
}

/**
 * Wire server-load failure fallbacks for a shell window.
 *
 * @param {BrowserWindow} win
 */
function registerNavigationFallbacks(win) {
  // Server unreachable / DNS failure / TLS error → fall back to the setup
  // page with the failure shown, instead of stranding the user on Chromium's
  // raw error surface with no way back. The saved server_url is left intact:
  // the server may simply be down, and Connect retries it.
  win.webContents.on(
    "did-fail-load",
    (_event, errorCode, errorDescription, validatedURL, isMainFrame) => {
      if (!isMainFrame) return;
      if (errorCode === ERR_ABORTED) return;
      // Browser-mode login requests are deliberately blocked while the shell renews the cookie.
      if (errorCode === ERR_BLOCKED_BY_CLIENT && usesBrowserAuth(pinnedOrigin(win))) return;
      handleServerLoadFailure(win, errorCode, errorDescription, validatedURL);
    },
  );

  // HTTP 4xx/5xx commits as a successful navigation in Chromium (empty body
  // → black window), so did-fail-load never fires. did-navigate is
  // main-frame-only and carries httpResponseCode; reuse the setup-page
  // fallback so the user sees the status and can change server / retry.
  let navigations = 0;
  let latestPageLoaded = false;
  win.webContents.on("did-navigate", (_event, url, httpResponseCode, httpStatusText) => {
    const navigation = ++navigations;
    latestPageLoaded = httpResponseCode < 400;
    if (httpResponseCode < 400) return;
    const state = windows.get(win);
    const failedOrigin = originOf(url ?? "");
    if (failedOrigin !== state?.origin) return;
    diagnostics.record("navigation_failed", { origin: failedOrigin, status: httpResponseCode });
    const status = httpStatusText
      ? `${httpResponseCode} ${httpStatusText}`
      : `HTTP ${httpResponseCode}`;
    const overloaded =
      httpResponseCode === 429 || (httpResponseCode >= 500 && httpResponseCode <= 599);
    if (overloaded && state.serverUrl && usesBrowserAuth(pinnedOrigin(win))) {
      // The workspace may be restarting or shedding load: retry behind the overlay.
      console.warn("[omnigent] databricks auth: page load failed", {
        origin: failedOrigin,
        status: httpResponseCode,
      });
      databricksAuth?.rejectConnection(win);
      pinWindow(win, null);
      const options = { hint: UNAVAILABLE_HINT, finalMessage: status };
      if (scheduleReconnect(win, state.serverUrl, url, options)) return;
    }
    const serverUrl = state.serverUrl;
    if (httpResponseCode === 403 && serverUrl && usesBrowserAuth(pinnedOrigin(win))) {
      // Off the VPN the IP access list refuses the page; a session renewal tells
      // that (reconnect behind the overlay) apart from a real 403.
      const replaced = () => navigation !== navigations && latestPageLoaded;
      const checked = databricksAuth?.checkSession(win, "forbidden page load", replaced);
      if (checked) {
        void checked.then((connected) => {
          if (connected && navigation === navigations) showConnectFailure(win, serverUrl, status);
        });
        return;
      }
    }
    showConnectFailure(win, serverUrl ?? url ?? "", status);
  });
}

/**
 * Create a shell window and load a destination, in priority order:
 *   1. `opts.path` joined onto `opts.serverUrl` (a deep link opening a
 *      specific conversation on a specific server).
 *   2. `targetUrl`, when given (used by "New Window" to clone the current
 *      window's exact URL — e.g. a specific conversation).
 *   3. the saved server URL (the normal launch path).
 *   4. the bundled setup page (first run / no server configured).
 *
 * `opts.serverUrl` and `opts.path` decouple the window's server IDENTITY
 * (clean, no conversation path — used by host/server CLI commands) from the
 * loaded URL: a deep link loads ``${serverUrl}${path}`` but stores
 * ``serverUrl`` without the ``/c/<id>`` (see resolveServerPath). Without an
 * explicit ``opts.serverUrl``, the identity is the loaded URL, preserving the
 * behavior of the existing New Window / launch callers.
 *
 * @param {string} [targetUrl] Explicit http(s) URL to load instead of the
 *   saved server. Anything not http(s) is ignored (we never load file:// or
 *   internal URLs from an untrusted caller).
 * @param {{
 *   ephemeral?: boolean,
 *   serverUrl?: string,
 *   path?: string,
 *   role?: string,
 *   windowOptions?: Electron.BrowserWindowConstructorOptions,
 *   sessionWindowId?: string,
 * }} [opts]
 *   ``ephemeral: true`` creates a debug multi-server window: it opens on the
 *   setup page (ignoring the saved server) and a URL connected from it is
 *   pinned to this window only, never persisted to settings. ``serverUrl`` +
 *   ``path`` open a deep-link conversation (server identity vs. load URL).
 *   A ``role`` other than ``"main"`` builds a panel from ``windowOptions``: it
 *   loads and signs in like any window, but skips the main window's saved
 *   bounds, placement and update overlay, and app-level actions skip it.
 *   ``sessionWindowId`` marks a main window popped out for one session: it
 *   opens at the session-window size and never saves its bounds as the main
 *   window's.
 * @returns {BrowserWindow}
 */
function createWindow(targetUrl, opts = {}) {
  const ephemeral = opts.ephemeral === true;
  const role = opts.role ?? "main";
  const isMain = role === "main";
  const sessionWindowId = isMain ? opts.sessionWindowId : undefined;
  const savedBounds = isMain && !sessionWindowId ? loadSavedWindowBounds() : null;
  const defaultSize = sessionWindowId ? SESSION_WINDOW_SIZE : { width: 1280, height: 860 };
  const mainWindowOptions = {
    width: savedBounds?.width ?? defaultSize.width,
    height: savedBounds?.height ?? defaultSize.height,
    // Without saved coordinates Electron centers the window.
    ...(savedBounds ? { x: savedBounds.x, y: savedBounds.y } : {}),
    // Narrow enough to tile beside other windows; the docked sidebar (at most half the window)
    // still leaves the chat room for its composer.
    minWidth: 480,
    // Tall enough that the bundled setup page (logo, Start-locally, divider,
    // URL field, Connect, and a few recents) fits without overflowing.
    minHeight: 600,
    title: "Omnigent",
    backgroundColor: "#0b0b0c",
    // macOS: hide the native title bar but keep the traffic lights, inset
    // into the content. The web layer provides the drag surface + clearance
    // (see web `[data-electron-mac]` rules and the setup page's
    // .drag-strip). Other platforms keep their native frame — `hiddenInset`
    // is macOS-only and a frameless window without `titleBarOverlay` would
    // lose its window controls there.
    ...(process.platform === "darwin"
      ? {
          titleBarStyle: "hiddenInset",
          // Center the ~14px native controls at y=24px in the 48px title bar.
          // Keep the web layer's macOS clearance in index.css aligned with this.
          trafficLightPosition: { x: 16, y: 17 },
        }
      : {}),
  };
  const win = new BrowserWindow({
    ...(isMain ? mainWindowOptions : opts.windowOptions),
    webPreferences: {
      // Security: the SPA is remote/untrusted relative to the shell, so we
      // keep Node out of the renderer and isolate the preload's context.
      preload: path.join(__dirname, "preload.js"),
      contextIsolation: true,
      nodeIntegration: false,
      // Packaged builds expose DevTools only after the macOS user explicitly
      // opts in through the DeveloperMode user default.
      devTools: developerModeEnabled(),
      // Electron passes HTML5 drag-drop through to the page by default (no
      // native handler intercepts it), so images drop onto the composer
      // textbox with no extra work.
      spellcheck: true,
    },
  });
  const sendFullScreenState = () => {
    if (!win.isDestroyed()) {
      win.webContents.send("omnigent:full-screen-changed", win.isFullScreen());
    }
  };
  win.on("enter-full-screen", sendFullScreenState);
  win.on("leave-full-screen", sendFullScreenState);
  // A right sidebar closed while full screen or maximized shrinks the window once it's restored.
  const restoreRightSidebarWindow = () => rightSidebarWindow.restored(win);
  win.on("leave-full-screen", restoreRightSidebarWindow);
  win.on("unmaximize", restoreRightSidebarWindow);
  win.on("resize", restoreRightSidebarWindow);
  // A new page doesn't know about the window's growth, so it mustn't shrink by it later.
  win.webContents.on("did-start-navigation", (_event, _url, isInPlace, isMainFrame) => {
    if (isMainFrame && !isInPlace) rightSidebarWindow.forget(win);
  });
  win.webContents.on("render-process-gone", () => rightSidebarWindow.forget(win));
  const explicit =
    typeof targetUrl === "string" && /^https?:\/\//i.test(targetUrl) ? targetUrl : undefined;
  // CLI config stores the API mount; Electron boots the browser-facing SPA.
  const saved = normalizeSavedServerUrl(loadSettings().server_url);
  // serverUrl: the window's server IDENTITY for host/server CLI commands
  // (``omnigent host --server``, ``omnigent login``, ``serverAuthed``) — the
  // origin or origin+mount, WITHOUT the conversation path. Prefer an explicit
  // override (deep link); else the explicit target (New Window cloning a
  // sibling — preserves prior behavior); else the saved default for normal
  // windows; else null (ephemeral windows start on the setup page).
  const serverUrl =
    (typeof opts.serverUrl === "string" && opts.serverUrl.length > 0 ? opts.serverUrl : null) ??
    explicit ??
    (ephemeral ? null : typeof saved === "string" && saved.length > 0 ? saved : null);
  // loadUrl: what the webContents actually loads. A deep-link path resolves
  // under the server URL (mount-aware — see resolveServerPath); an explicit
  // target (New Window) loads that exact URL; otherwise load the server URL.
  const loadUrl =
    (typeof opts.path === "string" && opts.path.length > 0 && serverUrl
      ? resolveServerPath(serverUrl, opts.path)
      : null) ??
    explicit ??
    serverUrl;
  // A serverUrl that doesn't parse (hand-edited/corrupt settings.json) is
  // treated as "no server configured" rather than crashing window creation.
  const destinationOrigin = serverUrl ? originOf(serverUrl) : null;
  const destination = destinationOrigin ? loadUrl : null;
  // The update overlay is a child window; a panel gets none, so it never surfaces one.
  if (isMain) updateOverlay.ensureOverlay(win);
  windows.set(win, {
    // Pin to the destination's origin up front; setup-page windows stay
    // unpinned (null) until the user connects them.
    origin: destinationOrigin,
    // Clean server identity (no conversation path) for host/server CLI
    // commands; ``loadUrl`` (possibly /c/<id>) is what gets loaded below.
    serverUrl: destination ? serverUrl : null,
    ephemeral,
    role,
    ...(sessionWindowId ? { sessionWindowId } : {}),
    badgeCount: 0,
    // Per-conversation embedded-browser view registry for this window.
    browserRegistry: createBrowserRegistryForWindow(win),
  });
  // A hung page can't act on Close, so ⌘W closes its window directly meanwhile.
  win.webContents.on("did-navigate", () => {
    const state = windows.get(win);
    if (state) state.unresponsive = false;
  });
  win.webContents.on("unresponsive", () => {
    const state = windows.get(win);
    if (state) state.unresponsive = true;
  });
  win.webContents.on("responsive", () => {
    const state = windows.get(win);
    if (state) state.unresponsive = false;
  });
  // A page's beforeunload objecting (unsaved changes) cancels a close or reload with no
  // prompt unless main asks: ask, as a browser would.
  win.webContents.on("will-prevent-unload", (event) => {
    // Quitting has already stopped the server, so staying would leave a broken app.
    if (quitConfirmation.isQuitting()) {
      event.preventDefault();
      return;
    }
    const choice = dialog.showMessageBoxSync(win, {
      type: "question",
      title: "Omnigent",
      message: "Leave this page?",
      detail: "Changes you made may not be saved.",
      buttons: ["Leave", "Stay"],
      defaultId: 0,
      cancelId: 1,
      noLink: true,
    });
    if (choice === 0) event.preventDefault();
  });
  registerWorkspaceRootBounce(win.webContents, () => pinnedOrigin(win));
  // Show the return banner when the window navigates away from its server
  // (e.g. SSO) and stays away. The watch's on-away URL is the last committed
  // page on the server — subpage, mount path, and query args included.
  awayWatches.set(
    win,
    registerServerAwayWatch(win.webContents, {
      getPinnedOrigin: () => (usesBrowserAuth(pinnedOrigin(win)) ? null : pinnedOrigin(win)),
      delayMs: awayBannerDelayMs,
      debugLog: (message) => console.warn(`[omnigent] ${message}`),
      onAway: (returnUrl) => returnBanner.show(win, returnUrl ?? windows.get(win)?.serverUrl),
      onReturn: () => returnBanner.hide(win),
    }),
  );
  if (destination) {
    // All server entry points share auth preparation and resolved-origin manifest lookup.
    void loadServerUrl(win, serverUrl, undefined, { loadUrl: destination })
      .then(() => {
        // A saved server can predate the recents list. Backfill it only after
        // a successful cold load; explicit targets may be conversation URLs.
        if (!ephemeral && !explicit && serverUrl) {
          const settings = loadSettings();
          rememberRecentServer(settings, serverUrl);
          saveSettings(settings);
        }
      })
      .catch(() => {
        // Load failure falls back via did-fail-load → setup page w/ error.
      });
  } else {
    // ?ephemeral=1 only changes the setup page's copy (the window's
    // WindowState is the source of truth for persistence behavior).
    const search = new URLSearchParams();
    if (ephemeral) search.set("ephemeral", "1");
    if (serverUrl && !destinationOrigin) {
      // Fail loud on a corrupt hand-edited settings.json: show WHY the
      // window landed on setup instead of silently presenting a blank form.
      search.set("error", "saved server URL in settings.json is not a valid URL");
      search.set("url", serverUrl);
    }
    void loadSetupPage(win, search.toString());
  }

  // Page-initiated window.open / target=_blank: web links open in the
  // user's real browser and non-web schemes get a consent dialog. The one
  // exception — an OAuth sign-in popup, whose callback needs window.opener
  // and the opener's localStorage — opens as a hardened child window.
  // Conditions in popupPolicy.js; hardening in hardenOauthPopup.
  win.webContents.setWindowOpenHandler(({ url, disposition, features, frameName }) => {
    // A design tool's overlay: allowed only as about:blank, from the opening's owner, under
    // the unclaimed frame name designTools.start issued. Null for any other open.
    const designOverlay = sharedDesignTools().windowOpen(win, { url, frameName });
    if (designOverlay) return designOverlay;
    const origin = pinnedOrigin(win);
    if (usesBrowserAuth(origin) && isDatabricksLoginUrl(url, origin)) {
      getDatabricksAuth().recover(win);
      return { action: "deny" };
    }
    const decision = decideWindowOpen(
      { url, disposition, features },
      {
        openerOrigin: originOf(win.webContents.getURL()),
        pinnedOrigin: pinnedOrigin(win),
        extraPopupOrigins: loadSettings().popup_allowed_origins,
      },
    );
    if (decision.kind === "popup") {
      return {
        action: "allow",
        overrideBrowserWindowOptions: {
          autoHideMenuBar: true,
          webPreferences: {
            // Never inherit the shell preload's IPC bridges into
            // third-party sign-in pages.
            preload: POPUP_PRELOAD,
            sandbox: true,
            contextIsolation: true,
            nodeIntegration: false,
          },
        },
      };
    }
    if (decision.kind === "external") {
      void shell.openExternal(url);
    } else if (decision.kind === "protocol-consent") {
      void confirmExternalProtocol(win, url, decision.scheme);
    }
    // "ignore": unparseable URL from page content — nothing safe to open.
    return { action: "deny" };
  });

  // Fires only for window.open the handler above allowed (OAuth popups).
  win.webContents.on("did-create-window", (child) => hardenOauthPopup(child));

  registerNavigationFallbacks(win);
  registerBrowserViewDetachOnNavigate(win);
  registerConversationShownReset(win);
  registerDesktopCommandStateReset(win.webContents, () => {
    const state = windows.get(win);
    if (!state?.desktopCommands) return;
    state.desktopCommands = null;
    if (BrowserWindow.getFocusedWindow() === win) buildMenu();
  });
  registerPickListMenuYield(
    win.webContents,
    () => windows.get(win)?.desktopCommands?.pickListFocused === true,
  );
  // macOS trackpad swipes step back and forward, like a browser.
  win.on("swipe", (_event, direction) => {
    if (direction === "left") goInHistory(win, "go-back");
    else if (direction === "right") goInHistory(win, "go-forward");
  });

  // Databricks workspace-hosted Omnigent renders inside the workspace's
  // top-nav chrome (the SPA is a workspace page). On a dedicated desktop
  // window, hide it by overlaying Omnigent's own root — see
  // registerWorkspaceChromeHide, which wires the inject-on-did-finish-load.
  registerWorkspaceChromeHide(win.webContents);

  // The desktop never auto-connects this machine as a runner — on launch or on
  // connect. Connecting is an explicit action from the host menu.

  win.on("closed", () => {
    abortConnectionAttempt(win);
    cancelReconnect(win);
    databricksAuth?.reset(win);
    oidcAuth?.detach(win);
    // Destroy this window's embedded-browser views, else they leak webContents.
    try {
      windows.get(win)?.browserRegistry?.closeAll("window-closed");
    } catch {
      /* registry already torn down */
    }
    awayWatches.get(win)?.dispose();
    awayWatches.delete(win);
    windows.delete(win);
    updateBadge(); // drop this window's contribution from the app-wide badge
    // Off macOS the app quits once every window has closed, so panels go with the last main
    // one. Destroyed, not closed: a panel page's beforeunload must not keep the app running.
    if (isMain && process.platform !== "darwin" && mainWindows().length === 0) {
      for (const panel of [...windows.keys()]) if (!panel.isDestroyed()) panel.destroy();
    }
  });
  attachContextMenu(win);
  if (isMain) {
    cascadeIfCovering(win);
    if (savedBounds?.maximized) win.maximize();
    if (!sessionWindowId) trackWindowBounds(win);
    closePanelsOnSignIn(win);
  }
  return win;
}

/** Maximum number of spelling suggestions offered in the context menu. */
const MAX_SPELL_SUGGESTIONS = 5;

/**
 * Attach a right-click context menu to a window's webContents. Electron
 * ships NO context menu by default, so without this there is no
 * copy/paste/spell-suggestion UI anywhere in the app.
 *
 * The menu is built per-invocation from Chromium's hit-test `params`:
 *   - spelling suggestions + "Add to Dictionary" over a misspelled word
 *     (`spellcheck: true` is set on the window's webPreferences),
 *   - Copy Link Address over a link,
 *   - Copy Image over an image (e.g. a previewed PNG — the shell menu is the
 *     only copy affordance for it; there is no browser-native fallback),
 *   - Cut / Copy / Paste / Select All in editable fields, Copy over a
 *     text selection — each enabled per Chromium's `editFlags`.
 * Right-clicking dead space shows nothing (no popup) rather than a menu
 * of disabled items.
 *
 * @param {BrowserWindow} win The shell window to attach to.
 */
function attachContextMenu(win) {
  win.webContents.on("context-menu", (_event, params) => {
    /** @type {Electron.MenuItemConstructorOptions[]} */
    const template = [];

    if (params.misspelledWord) {
      for (const suggestion of params.dictionarySuggestions.slice(0, MAX_SPELL_SUGGESTIONS)) {
        template.push({
          label: suggestion,
          click: () => win.webContents.replaceMisspelling(suggestion),
        });
      }
      template.push({
        label: "Add to Dictionary",
        click: () => win.webContents.session.addWordToSpellCheckerDictionary(params.misspelledWord),
      });
      template.push({ type: "separator" });
    }

    if (params.linkURL) {
      template.push({
        label: "Copy Link Address",
        click: () => clipboard.writeText(params.linkURL),
      });
      template.push({ type: "separator" });
    }

    if (params.mediaType === "image" && params.hasImageContents) {
      template.push({
        label: "Copy Image",
        click: () => win.webContents.copyImageAt(params.x, params.y),
      });
      template.push({ type: "separator" });
    }

    if (params.isEditable) {
      template.push(
        { role: "cut", enabled: params.editFlags.canCut },
        { role: "copy", enabled: params.editFlags.canCopy },
        { role: "paste", enabled: params.editFlags.canPaste },
        { role: "selectAll", enabled: params.editFlags.canSelectAll },
      );
    } else if (params.selectionText.trim() !== "") {
      template.push({ role: "copy" });
    }

    // Drop a trailing separator (e.g. link menu over a non-editable,
    // unselected area) and skip the popup entirely when nothing applies.
    while (template.length > 0 && template[template.length - 1].type === "separator") {
      template.pop();
    }
    if (template.length === 0) return;
    Menu.buildFromTemplate(template).popup({ window: win });
  });
}

// ---------------------------------------------------------------------------
// Find in page. Cmd/Ctrl+F opens a small frameless child window (the bundled
// find/index.html) anchored to the parent's top-right corner; the actual
// search runs in the main process against the PARENT's webContents via
// findInPage. A child window (rather than DOM injected into the remote SPA)
// keeps the shell's hands off server-controlled pages entirely.
// ---------------------------------------------------------------------------

/**
 * The open find bar per shell window. At most one bar per window; absent
 * when the window has no bar open.
 * @type {Map<BrowserWindow, BrowserWindow>} shell window → its find bar
 */
const findBars = new Map();
/** Count of find opens per shell window, so only the latest selection read applies. */
const findOpenGenerations = new WeakMap();
/** Per find bar, resolves once it has shown and its page can take a prefill. */
const findBarsShown = new WeakMap();

/**
 * Anchor a find bar to its parent's top-right content corner. Called at
 * creation and again whenever the parent moves or resizes.
 *
 * @param {BrowserWindow} target The shell window being searched.
 * @param {BrowserWindow} bar The find bar child window.
 */
function positionFindBar(target, bar) {
  if (target.isDestroyed() || bar.isDestroyed()) return;
  const content = target.getContentBounds();
  bar.setBounds({
    x: content.x + content.width - FIND_BAR_WIDTH - FIND_BAR_INSET,
    y: content.y + FIND_BAR_INSET,
    width: FIND_BAR_WIDTH,
    height: FIND_BAR_HEIGHT,
  });
}

/**
 * Open the find bar for a shell window (or re-focus the one already open).
 * The bar is a frameless always-on-top-of-parent child window with its own
 * narrow preload (`find_preload.js`); search results stream back to it via
 * the parent webContents' `found-in-page` event.
 *
 * @param {BrowserWindow} target The shell window to search.
 */
function openFindBar(target) {
  const existing = findBars.get(target);
  const isOpen = existing !== undefined && !existing.isDestroyed();
  const generation = (findOpenGenerations.get(target) ?? 0) + 1;
  findOpenGenerations.set(target, generation);
  // Cmd/Ctrl+F from inside the bar keeps its query; from the page, a selection
  // replaces it. Read before find-opened re-renders the transcript.
  const seed =
    isOpen && existing.isFocused() ? Promise.resolve(null) : readFindSeed(target.webContents);
  // A later open, even from inside the bar, supersedes a read still in flight.
  const prefill = (bar) =>
    Promise.all([seed, findBarsShown.get(bar)]).then(([text]) => {
      if (findOpenGenerations.get(target) === generation) prefillFindBar(bar, text);
    });
  // The menu item opens the bar without a page keydown; the page must still
  // render every transcript row for find to reach off-screen messages.
  target.webContents.send("omnigent:find-opened");
  if (isOpen) {
    existing.focus();
    existing.webContents.send("omnigent:find-activate");
    void prefill(existing);
    return;
  }
  const bar = new BrowserWindow({
    parent: target,
    frame: false,
    resizable: false,
    movable: false,
    minimizable: false,
    maximizable: false,
    fullscreenable: false,
    // Transparent so the page's rounded-corner card is the visible shape.
    transparent: true,
    show: false,
    webPreferences: {
      preload: path.join(__dirname, "find_preload.js"),
      contextIsolation: true,
      nodeIntegration: false,
    },
  });
  findBars.set(target, bar);
  findBarsShown.set(
    bar,
    new Promise((resolve) => {
      bar.once("ready-to-show", resolve);
    }),
  );
  void bar.loadFile(FIND_PAGE);

  const reposition = () => positionFindBar(target, bar);
  const onFound = (_event, result) => {
    if (bar.isDestroyed()) return;
    bar.webContents.send("omnigent:find-result", {
      active: result.activeMatchOrdinal,
      matches: result.matches,
    });
  };
  // Results belong to the searched conversation, so switching closes the bar.
  const openedIn = findConversationId(target.webContents.getURL());
  const onNavigate = (_event, url, isMainFrame) => {
    if (isMainFrame && findConversationId(url) !== openedIn) bar.close();
  };
  target.on("resize", reposition);
  target.on("move", reposition);
  target.webContents.on("found-in-page", onFound);
  target.webContents.on("did-navigate-in-page", onNavigate);

  bar.once("ready-to-show", () => {
    reposition();
    bar.show();
  });
  void prefill(bar);
  bar.on("closed", () => {
    findBars.delete(target);
    if (target.isDestroyed()) return;
    target.removeListener("resize", reposition);
    target.removeListener("move", reposition);
    target.webContents.removeListener("found-in-page", onFound);
    target.webContents.removeListener("did-navigate-in-page", onNavigate);
    // Closing the parent (Cmd+W) destroys its webContents before this child's
    // "closed" fires, while the parent window itself is not yet destroyed.
    if (target.webContents.isDestroyed()) return;
    target.webContents.stopFindInPage("clearSelection");
    target.focus();
  });
}

// Make the page's selected text the bar's query; a null seed leaves the bar as is.
function prefillFindBar(bar, text) {
  if (text === null || bar.isDestroyed()) return;
  bar.webContents.send("omnigent:find-prefill", { text });
}

/** The conversation a shell URL shows, or null. Routes end in `/c/<id>` after any mount. */
function findConversationId(url) {
  return /\/c\/([^/]+)\/?$/.exec(URL.parse(url)?.pathname ?? "")?.[1] ?? null;
}

/**
 * The shell window Cmd/Ctrl+F should act on. Like activeWindow(), but when
 * the focused window is a find BAR (focus sits in its input), the shortcut
 * targets the bar's parent shell window rather than falling back to an
 * arbitrary one.
 *
 * @returns {BrowserWindow | null}
 */
function findTargetForShortcut() {
  const focused = BrowserWindow.getFocusedWindow();
  // A panel has no find, and the main window behind it isn't what the user is looking at.
  if (windows.has(focused) && !isMainWindow(focused)) return null;
  if (focused && !windows.has(focused)) {
    const parent = focused.getParentWindow();
    if (parent && windows.has(parent)) return parent;
  }
  return activeWindow();
}

/**
 * Resolve which shell window a find-bar IPC message controls: the entry in
 * `findBars` whose bar owns the sending webContents. Null for senders that
 * aren't a live find bar — callers must drop those messages.
 *
 * @param {Electron.IpcMainEvent} event
 * @returns {BrowserWindow | null}
 */
function findBarTarget(event) {
  for (const [target, bar] of findBars) {
    if (!bar.isDestroyed() && bar.webContents === event.sender) return target;
  }
  return null;
}

/**
 * True when an IPC event was sent by the bundled find bar page. Same
 * path-compare approach as isSetupPageSender.
 *
 * @param {Electron.IpcMainEvent} event
 * @returns {boolean}
 */
function isFindBarSender(event) {
  const frameUrl = event.senderFrame?.url ?? "";
  let url;
  try {
    url = new URL(frameUrl);
  } catch {
    return false;
  }
  return url.protocol === "file:" && url.pathname === FIND_PAGE_URL.pathname;
}

/**
 * Open a new window cloning the focused window's current URL when it's a
 * loaded server page, so "New Window" lands on the same place (and the user
 * can then navigate it to a different conversation). Falls back to a plain
 * new window on the saved server when there's no usable current URL.
 */
function newWindow() {
  const win = activeWindow();
  const current = withoutSessionWindowQuery(win?.webContents.getURL());
  // Cloning an ephemeral (multi-server) window keeps the clone
  // ephemeral, so Change Server… from it still won't touch saved settings.
  // The clone's server is its source's, not its /c/<id> URL (browserTabs.js keys tabs by it).
  createWindow(current, {
    ephemeral: win ? windows.get(win)?.ephemeral === true : false,
    serverUrl: (win && windows.get(win)?.serverUrl) || undefined,
  });
}

/**
 * Dev-only: clear the focused window's session cookie (DBAUTH, or the OIDC
 * session cookie) without forcing navigation. The cookie lifecycle renews it.
 */
async function simulateSessionExpiry() {
  const win = activeWindow();
  const origin = win ? pinnedOrigin(win) : null;
  if (!origin) return;
  const name = usesOidcBrowserAuth(win) ? windows.get(win).oidcCookie : "DBAUTH";
  const cleared = await removeSessionCookies(origin, name);
  console.log(`[omnigent] dev: cleared ${cleared} ${name} cookie(s) for ${origin}`);
}

/** Remove every `name` cookie the default session holds for `origin`. */
async function removeSessionCookies(origin, name) {
  const ses = session.defaultSession;
  const cookies = await ses.cookies.get({ url: origin, name });
  await Promise.all(
    cookies.map((c) => {
      const scheme = c.secure ? "https" : "http";
      const host =
        c.domain && c.domain.startsWith(".")
          ? c.domain.slice(1)
          : c.domain || new URL(origin).hostname;
      return ses.cookies.remove(`${scheme}://${host}${c.path || "/"}`, c.name);
    }),
  );
  return cookies.length;
}

/** The connect-screen message when a sign-out couldn't clear everything. */
function signOutIncompleteMessage(server) {
  return `Couldn't finish signing out of ${server}; its saved sign-in may still be used. Connect, then sign out again.`;
}

/** Keep Server → Sign Out of Server in step with the focused window. */
function updateSignOutMenuItem() {
  const item = Menu.getApplicationMenu?.()?.getMenuItemById?.("sign_out_server");
  if (!item) return;
  const win = activeWindow();
  item.enabled = Boolean(win && canSignOutOfServer(win));
}

/** Whether the shell can sign a window's server out (browser-auth servers only). */
function canSignOutOfServer(win) {
  // An OIDC window qualifies once its sign-in finished and the session is attached.
  if (usesOidcBrowserAuth(win)) return oidcAuth?.isAttached(win) === true;
  return usesBrowserAuth(pinnedOrigin(win));
}

/**
 * Sign the window's server out: forget its stored credentials and session, and
 * return every window on that server to the connect screen. The next Connect
 * signs in through the browser, which is how a user picks another account.
 *
 * @returns {Promise<boolean>} false when the server's sign-in isn't the shell's.
 */
async function signOutOfServer(win) {
  const origin = pinnedOrigin(win);
  if (!origin || !canSignOutOfServer(win)) return false;
  // The server's floating panel goes too; the next open builds one for whoever signs in.
  floatingComposerController?.closePanels((serverUrl) => originOf(serverUrl) === origin);
  if (usesOidcBrowserAuth(win)) return getOidcAuth().signOutWindow(win);
  const existing = databricksSignOuts.get(origin);
  if (existing) return existing;
  // Registered before anything awaits, so a window that starts connecting to
  // this workspace meanwhile waits for the credentials to be gone.
  const pending = signOutOfDatabricks(origin);
  databricksSignOuts.set(origin, pending);
  try {
    return await pending;
  } finally {
    if (databricksSignOuts.get(origin) === pending) databricksSignOuts.delete(origin);
  }
}

/** The Databricks half of {@link signOutOfServer}. */
async function signOutOfDatabricks(origin) {
  // Leave the workspace in every window first, so no new renewal starts and
  // removing the cookie reads as a sign-out rather than an expiry.
  // A window behind the reconnect overlay is already unpinned, but its pending
  // reconnect still targets this workspace, so it is signed out too.
  const reconnectTarget = (w) => reconnects.get(w)?.serverUrl ?? null;
  const affected = [...windows]
    .filter(
      ([w, s]) =>
        !w.isDestroyed() && (s.origin === origin || originOf(reconnectTarget(w) ?? "") === origin),
    )
    .map(([w, state]) => ({
      w,
      serverUrl: state.serverUrl ?? reconnectTarget(w) ?? origin,
      ephemeral: state.ephemeral,
    }));
  for (const { w } of affected) {
    cancelReconnect(w);
    pinWindow(w, null);
    setWindowServerUrl(w, null);
    w.webContents.stop();
  }
  // A renewal already running could otherwise save its token and cookie
  // after they are cleared, quietly signing the user back in.
  await databricksAuth?.whenSettled(origin);
  await whenDatabricksRefreshSettled(origin);
  // Each step runs even if another fails, and a partial sign-out says so.
  let complete = true;
  try {
    forgetDatabricksToken(origin);
  } catch (error) {
    complete = false;
    console.warn("[omnigent] databricks auth: could not forget the stored token", {
      origin,
      error,
    });
  }
  try {
    await removeSessionCookies(origin, "DBAUTH");
  } catch (error) {
    complete = false;
    console.warn("[omnigent] databricks auth: could not clear DBAUTH", { origin, error });
  }
  // A partial sign-out still sends the next Connect through the browser, so
  // switching accounts works even if old credentials linger.
  if (complete) databricksBrowserSignInRequired.delete(origin);
  else databricksBrowserSignInRequired.add(origin);
  for (const { w, serverUrl, ephemeral } of affected) {
    if (w.isDestroyed()) continue;
    // A reconnect may have re-pinned the window while sign-out waited.
    pinWindow(w, null);
    setWindowServerUrl(w, null);
    const params = new URLSearchParams({ url: serverUrl });
    if (!complete) params.set("error", signOutIncompleteMessage(serverDisplayName(serverUrl)));
    if (ephemeral) params.set("ephemeral", "1");
    void loadSetupPage(w, params.toString());
  }
  console.log("[omnigent] databricks auth: signed out", {
    origin,
    windows: affected.length,
    complete,
  });
  return complete;
}

/** Dev-only: mutate cached credentials without initiating renewal or navigation. */
async function changeCachedOAuthToken(tokenType) {
  const win = activeWindow();
  const origin = win ? pinnedOrigin(win) : null;
  if (win && origin && usesOidcBrowserAuth(win)) {
    // An OIDC window's access token is its session cookie (Simulate Session
    // Expiry); only the refresh grant is cached separately.
    const removed =
      tokenType === "refresh" && oidcCredentials.removeStoredGrant(windows.get(win).serverUrl);
    if (removed) {
      console.log(
        `[omnigent] dev: removed the cached refresh token for ${origin}; no refresh requested`,
      );
    } else {
      await dialog.showMessageBox(win, {
        type: "info",
        message:
          tokenType === "refresh"
            ? "No cached refresh token for this server."
            : "OIDC sessions cache no separate access token. Use Simulate Session Expiry.",
        buttons: ["OK"],
      });
    }
    return;
  }
  if (!origin || !usesBrowserAuth(origin) || originOf(win.webContents.getURL()) !== origin) {
    await dialog.showMessageBox({
      type: "info",
      message: "Connect to a Databricks workspace using browser OAuth first.",
      buttons: ["OK"],
    });
    return;
  }
  try {
    const update = tokenType === "access" ? expireStoredAccessToken : removeStoredRefreshToken;
    if (!update(origin)) {
      await dialog.showMessageBox(win, {
        type: "info",
        message: `No cached OAuth ${tokenType} token for this workspace.`,
        buttons: ["OK"],
      });
      return;
    }
    const action =
      tokenType === "access"
        ? "expired the cached access token"
        : "removed the cached refresh token";
    console.log(`[omnigent] dev: ${action} for ${origin}; no refresh requested`);
  } catch (error) {
    if (!win.isDestroyed()) {
      await dialog.showMessageBox(win, {
        type: "error",
        message: "Could not update the cached OAuth token",
        detail: error.message,
        buttons: ["OK"],
      });
    }
  }
}

/**
 * Ask the user before handing a non-web URL to an OS protocol handler
 * (vscode://, ssh://, …). Mirrors the external-protocol prompt every browser
 * shows: the dialog displays the requesting page's origin and the FULL,
 * unabbreviated URL (protocol handlers have a history of argument-injection
 * bugs, so the user must be able to see exactly what is passed), with
 * Cancel as the default button.
 *
 * "Always allow" is offered only while the window's top-level page is on
 * its pinned server origin, and the grant is persisted per
 * (scheme, server origin) in settings.json under `allowed_protocols` —
 * trusting vscode:// links from your own server must not trust them from
 * every page this window ever visits.
 *
 * @param {BrowserWindow} win The window whose page requested the URL.
 * @param {string} url The full URL to open, e.g. ``"vscode://file/x.py"``.
 * @param {string} scheme The URL's scheme including the colon,
 *   e.g. ``"vscode:"``.
 */
async function confirmExternalProtocol(win, url, scheme) {
  const pinned = pinnedOrigin(win);
  // The persisted grant applies only when the user is actually ON the
  // pinned server — a foreign page reached via redirect gets a fresh
  // prompt even for an always-allowed scheme.
  const onPinnedServer = pinned !== null && originOf(win.webContents.getURL()) === pinned;
  const allowedSchemes = loadSettings().allowed_protocols?.[pinned] ?? [];
  if (onPinnedServer && allowedSchemes.includes(scheme)) {
    void shell.openExternal(url);
    return;
  }
  const requester = originOf(win.webContents.getURL());
  const { response, checkboxChecked } = await dialog.showMessageBox(win, {
    type: "warning",
    buttons: ["Cancel", "Open"],
    defaultId: 0, // Cancel is the safe default
    cancelId: 0,
    message: `Open this ${scheme.slice(0, -1)} link?`,
    detail: `${requester ?? "This page"} wants to open:\n\n${url}`,
    checkboxLabel: onPinnedServer
      ? `Always allow ${scheme.slice(0, -1)} links from ${new URL(pinned).host}`
      : undefined,
    checkboxChecked: false,
  });
  if (response !== 1) return;
  if (checkboxChecked && onPinnedServer) {
    const settings = loadSettings();
    const grants = settings.allowed_protocols ?? {};
    const schemes = grants[pinned] ?? [];
    if (!schemes.includes(scheme)) schemes.push(scheme);
    grants[pinned] = schemes;
    settings.allowed_protocols = grants;
    saveSettings(settings);
  }
  void shell.openExternal(url);
}

/**
 * Confirm — via a native, main-process dialog the web page cannot draw over,
 * forge a click on, or auto-dismiss — that the user really wants to enroll THIS
 * machine as a runner ("host") for the window's pinned server. Hosting executes
 * agent code and commands the server dispatches, so the README's "opt-in and
 * explicit" contract has to be enforced HERE, not by a click in the
 * server-served SPA: that click is code the server controls, so a malicious or
 * compromised server could call `controlHost("start")` from page-load JS and
 * silently enroll the machine. The authorization must originate from a surface
 * the page can't reach.
 *
 * Mirrors {@link confirmExternalProtocol}: the prompt offers Don't Allow / Allow
 * Once / Always Allow, and "Always Allow" persists the grant per server origin
 * in settings.json under `allowed_hosting_origins`. That remember-me button is
 * offered only while the window's top-level page is actually on its pinned
 * origin (a foreign page reached via redirect can be allowed once, never
 * remembered). An already-approved origin connects with NO dialog — so a trusted
 * server is asked exactly once and the steady-state UX is unchanged.
 *
 * @param {BrowserWindow | null | undefined} win The window requesting hosting.
 * @returns {Promise<boolean>} True when hosting is authorized.
 */
async function confirmHostEnrollment(win) {
  if (!win) return false;
  const pinned = pinnedOrigin(win);
  if (!pinned) return false;
  // Only honor (and offer to persist) the grant while the visible top-level
  // page is the pinned server itself — never a foreign page that reached a
  // pinned window via redirect.
  const onPinnedServer = originOf(win.webContents.getURL()) === pinned;
  const approved = loadSettings().allowed_hosting_origins ?? [];
  if (onPinnedServer && Array.isArray(approved) && approved.includes(pinned)) return true;

  let host = pinned;
  try {
    host = new URL(pinned).host;
  } catch {
    // Keep the full origin string if it somehow doesn't parse.
  }
  // Brand the OS dialog as the app (title + bundled icon) so it reads as
  // Omnigent's own prompt rather than an anonymous system alert; in a packaged
  // build macOS already shows the app icon, but `electron .` (dev) shows the
  // generic Electron tile without this.
  const icon = nativeImage.createFromPath(ICON_PNG);
  // macOS/iOS-style permission buttons: deny, allow this once, or allow and
  // remember. "Always Allow" persists the grant, so it's offered only while the
  // visible top-level page is the pinned server itself — a foreign page reached
  // via redirect can be allowed once, but never remembered.
  const ALLOW_ONCE = 1;
  const ALWAYS_ALLOW = 2;
  const buttons = onPinnedServer
    ? ["Don't Allow", "Allow Once", "Always Allow"]
    : ["Don't Allow", "Allow Once"];
  const { response } = await dialog.showMessageBox(win, {
    type: "warning",
    icon: icon.isEmpty() ? undefined : icon,
    title: "Omnigent",
    message: `Allow ${host} to manage Omnigent on this machine?`,
    detail:
      `${pinned} wants to connect this machine as a runner. While connected, it ` +
      `can execute agent code and commands here on its behalf.\n\n` +
      `Only allow servers you trust.`,
    buttons,
    defaultId: 0, // deny is the safe default (Esc / Enter both decline)
    cancelId: 0,
    noLink: true,
  });
  if (response !== ALLOW_ONCE && response !== ALWAYS_ALLOW) return false;
  // response === ALWAYS_ALLOW implies the 3-button (onPinnedServer) variant.
  if (response === ALWAYS_ALLOW) {
    const settings = loadSettings();
    const list = Array.isArray(settings.allowed_hosting_origins)
      ? settings.allowed_hosting_origins
      : [];
    if (!list.includes(pinned)) list.push(pinned);
    settings.allowed_hosting_origins = list;
    saveSettings(settings);
  }
  return true;
}

/**
 * Background attention cue: macOS only bounces the dock icon while the app is
 * unfocused; Windows/Linux only flash an unfocused window. Foreground banners
 * are requested separately by Electron and remain subject to OS settings.
 */
function signalForeground() {
  try {
    if (process.platform === "darwin" && app.dock) {
      if (activeWindow()?.isFocused()) return;
      // "informational" bounces once; "critical" bounces until focused. We use
      // the gentler one — this is an FYI, not an alert.
      app.dock.bounce("informational");
    } else {
      const win = activeWindow();
      if (win && !win.isFocused()) win.flashFrame(true);
    }
  } catch (err) {
    console.warn("[omnigent] signalForeground failed:", err);
  }
}

// ---------------------------------------------------------------------------
// Play the selected macOS sound via `afplay` in foreground and background.
// We explicitly silence the native toast to avoid duplicate sound. Preferences
// live in Settings → Notifications and persist in settings.json.
// ---------------------------------------------------------------------------

const SYSTEM_SOUNDS_DIR = "/System/Library/Sounds";
// A pleasant default that ships on every macOS. Used when nothing is saved or
// the saved name no longer resolves to a file.
const DEFAULT_NOTIFICATION_SOUND = "Glass";
// Fallback list if the system sounds dir can't be read (matches stock macOS).
const FALLBACK_SYSTEM_SOUNDS = [
  "Basso",
  "Blow",
  "Bottle",
  "Frog",
  "Funk",
  "Glass",
  "Hero",
  "Morse",
  "Ping",
  "Pop",
  "Purr",
  "Sosumi",
  "Submarine",
  "Tink",
];

/**
 * The macOS built-in notification sounds, by name (no extension), sorted.
 * Reads `/System/Library/Sounds` so the list tracks the OS; falls back to the
 * stock set if the directory can't be read.
 *
 * @returns {string[]} e.g. `["Basso", "Blow", ... "Tink"]`.
 */
function systemSoundNames() {
  try {
    const names = fs
      .readdirSync(SYSTEM_SOUNDS_DIR)
      .filter((f) => f.endsWith(".aiff"))
      .map((f) => f.replace(/\.aiff$/, ""));
    return names.length > 0 ? names.sort() : FALLBACK_SYSTEM_SOUNDS;
  } catch {
    return FALLBACK_SYSTEM_SOUNDS;
  }
}

/**
 * Whether the notification sound is enabled. Opt-in: OFF unless the user has
 * explicitly turned it on in Settings → Notifications, so a fresh install stays
 * silent until the user asks for sound.
 */
function notificationSoundEnabled() {
  return loadSettings().notification_sound_enabled === true;
}

function currentNotificationMode() {
  return loadSettings().notification_mode === "always" ? "always" : "when-away";
}

function broadcastNotificationMode(mode) {
  for (const [win, state] of windows) {
    if (state.origin && !win.isDestroyed()) {
      try {
        win.webContents.send("omnigent:notification-mode-changed", mode);
      } catch {
        // Window torn down between the check and the send.
      }
    }
  }
}

/**
 * The currently-selected system sound name, validated against what's installed.
 * Falls back to the default (then the first available) when the saved value is
 * missing or no longer present.
 *
 * @returns {string} A sound name guaranteed to be in `systemSoundNames()`.
 */
function currentNotificationSoundName() {
  const names = systemSoundNames();
  const saved = loadSettings().notification_sound_name;
  if (saved && names.includes(saved)) return saved;
  if (names.includes(DEFAULT_NOTIFICATION_SOUND)) return DEFAULT_NOTIFICATION_SOUND;
  return names[0];
}

/**
 * Play a macOS system sound by name via `afplay`, fire-and-forget. No-op off
 * macOS (afplay is macOS-only). Used both for live notifications and for the
 * explicit sound preview.
 *
 * @param {string} name A name from `systemSoundNames()`, e.g. `"Glass"`.
 */
function playSystemSound(name) {
  if (process.platform !== "darwin") return;
  const file = path.join(SYSTEM_SOUNDS_DIR, `${name}.aiff`);
  try {
    // Detached + unref'd so a slow play never holds up app quit.
    const child = execFile("afplay", [file], (err) => {
      if (err) console.warn("[omnigent] afplay failed:", err.message);
    });
    child.unref();
  } catch (err) {
    console.warn("[omnigent] failed to spawn afplay:", err);
  }
}

// Per-session sound throttle. The web layer can fire several notifications for
// one response (a turn that streams in chunks, status that flaps
// `running`→`idle`→`running`, or repeated tool-approval prompts), each tagged
// to the same session. The OS already collapses those into a single replaced
// toast via that tag, but our explicit `afplay` would otherwise sound on every
// one. Keyed by the notification's target (its navigatePath), so a burst for
// one session plays once while distinct sessions each still sound.
const SOUND_THROTTLE_MS = 3000;
/** @type {Map<string, number>} last play time (ms) keyed by session/target. */
const lastSoundAtByKey = new Map();

/**
 * Whether enough time has passed to sound again for `key`. Records "now" and
 * returns true on the first call for a key (or after the throttle window);
 * returns false during a burst so repeats for the same session stay quiet.
 *
 * @param {string} key Dedup key — the notification's navigatePath, else title.
 * @returns {boolean}
 */
function shouldPlayNotificationSound(key) {
  const now = Date.now();
  if (now - (lastSoundAtByKey.get(key) ?? 0) < SOUND_THROTTLE_MS) return false;
  lastSoundAtByKey.set(key, now);
  return true;
}

// Electron never emits `click` for a garbage-collected Notification, so the
// notify handler keeps each one alive until it is clicked or fails to show. The
// cap bounds the ones dismissed without a click, whose `close` isn't reliable.
const MAX_RETAINED_NOTIFICATIONS = 100;
/** @type {Set<Electron.Notification>} */
const retainedNotifications = new Set();

/**
 * Forget the saved server URL and return the focused window to the bundled
 * setup page so the user can enter a new one. For an ephemeral (debug
 * multi-server) window nothing was persisted, so only that window returns
 * to the setup page — the saved server stays untouched.
 */
function changeServer() {
  const win = activeWindow();
  const ephemeral = win ? windows.get(win)?.ephemeral === true : false;
  if (!ephemeral) {
    const settings = loadSettings();
    delete settings.server_url;
    saveSettings(settings);
  }
  if (win) {
    pinWindow(win, null); // back on the setup page → no trusted origin
    void loadSetupPage(win, ephemeral ? "ephemeral=1" : "");
  }
}

// ---------------------------------------------------------------------------
// Application menu — the conventional desktop layout: the app menu (macOS),
// File, Edit, View, Server, Window, and Help (Windows/Linux). Edit is built
// from Electron's standard roles, which wire up the platform text-editing
// shortcuts (Cmd/Ctrl-A/C/V/X/Z); a menu that drops those roles kills the
// shortcuts inside webview text fields.
// ---------------------------------------------------------------------------

async function exportDiagnostics() {
  const parent = activeWindow();
  try {
    const options = {
      title: "Export Omnigent Desktop Diagnostics",
      defaultPath: `Omnigent-desktop-diagnostics-${new Date().toISOString().slice(0, 10)}.jsonl`,
      filters: [{ name: "Diagnostic logs", extensions: ["jsonl"] }],
    };
    const { canceled, filePath } = parent
      ? await dialog.showSaveDialog(parent, options)
      : await dialog.showSaveDialog(options);
    if (canceled || !filePath) return;
    diagnostics.exportTo(filePath);
  } catch (error) {
    const options = {
      type: "error",
      title: "Could not export diagnostics",
      message: "Omnigent could not save the desktop diagnostics.",
      detail: error?.message ?? "Check that the destination is writable and try again.",
      buttons: ["OK"],
    };
    if (parent && !parent.isDestroyed()) await dialog.showMessageBox(parent, options);
    else await dialog.showMessageBox(options);
  }
}

function buildMenu() {
  const isMac = process.platform === "darwin";
  const aboutItem = aboutMenuItem("Omnigent", () => {
    aboutWindow.open(activeWindow());
  });
  const settingsItem = settingsMenuItem(() => {
    const target = focusedConnectedWindow(BrowserWindow.getFocusedWindow(), windows);
    sendOpenPath(target, SETTINGS_PATH);
  });
  // Update checks open the shell-owned About modal so the menu, update
  // prompt, and About item all converge on one status/progress surface.
  /** @type {Electron.MenuItemConstructorOptions[]} */
  const updateItems = [
    {
      id: "check_for_updates",
      label: "Check for Updates…",
      click: () => {
        aboutWindow.open(activeWindow());
        void updater.checkForUpdates({ manual: true }).catch(() => {});
      },
    },
    {
      id: "restart_to_update",
      label: "Restart to Update",
      visible: updater.getStatus().state === "downloaded",
      click: async () => {
        if (!updater.installUpdateNow()) {
          await dialog.showMessageBox(activeWindow(), {
            type: "info",
            title: "Omnigent",
            message: "No update is ready to install",
            detail: "Check for updates first, then download the new version.",
            buttons: ["OK"],
          });
        }
      },
    },
  ];
  const quitItems = quitConfirmation.menuItems();
  // Commands the focused window's SPA performs. Their items stay disabled
  // until that SPA reports it can run them (see desktopCommands.js).
  const commandWindow = focusedConnectedWindow(BrowserWindow.getFocusedWindow(), windows);
  const commandState = commandWindow ? windows.get(commandWindow)?.desktopCommands : null;
  const canRun = (command) => commandState?.commands.has(command) === true;
  const runCommand = (command) => sendDesktopCommand(desktopCommandTarget(command), command);

  /** @type {Electron.MenuItemConstructorOptions[]} */
  const template = [];

  // macOS keeps About, updates, Settings, and Quit in the app menu, next to
  // the standard roles Electron's composite appMenu role would otherwise provide.
  if (isMac) {
    template.push(
      macApplicationMenu(app.name, {
        about: aboutItem,
        updates: updateItems,
        settings: settingsItem,
        quit: quitItems,
      }),
    );
  }

  template.push({
    label: "File",
    submenu: [
      {
        id: "new_session",
        label: "New Session",
        accelerator: "CmdOrCtrl+N",
        click: () => sendOpenPath(activeWindow(), "/"),
      },
      {
        id: "new_window",
        label: "New Window",
        accelerator: "CmdOrCtrl+Shift+N",
        click: () => newWindow(),
      },
      {
        id: "new_server_window",
        // A second server in its own window. The connection is per-window —
        // it never replaces the saved default server.
        label: "New Window on Different Server…",
        click: () => createWindow(undefined, { ephemeral: true }),
      },
      { type: "separator" },
      {
        id: "new_terminal",
        label: "New Terminal",
        // Literal Control on every platform (⌃` on macOS), like most editors.
        accelerator: "Ctrl+`",
        enabled: canRun("new-terminal"),
        click: () => runCommand("new-terminal"),
      },
      {
        id: "new_browser_tab",
        label: "New Browser Tab",
        accelerator: "CmdOrCtrl+T",
        enabled: canRun("new-browser-tab"),
        click: () => focusAppAndSend("new-browser-tab"),
      },
      ...(nativeBrowserPreview
        ? [
            {
              label: currentBrowserPage(windows.get(activeWindow())?.browserRegistry)
                ? "Open Current Page in Native Browser"
                : "New Native Browser Window",
              click: () =>
                openNativeBrowserWindow({
                  BrowserWindow,
                  dialog,
                  initialUrl: currentBrowserPage(windows.get(activeWindow())?.browserRegistry),
                }),
            },
          ]
        : []),
      {
        id: "focus_address_bar",
        label: "Focus Address Bar",
        accelerator: "CmdOrCtrl+L",
        enabled: canRun("focus-address-bar"),
        click: () => focusAppAndSend("focus-address-bar"),
      },
      {
        id: "reopen_closed_tab",
        label: "Reopen Closed Tab",
        accelerator: "CmdOrCtrl+Shift+T",
        enabled: canRun("reopen-closed-tab"),
        click: () => focusAppAndSend("reopen-closed-tab"),
      },
      { type: "separator" },
      // Windows and Linux have no app menu, so Settings and Quit live here.
      ...(!isMac ? [settingsItem, { type: "separator" }] : []),
      {
        id: "close",
        label: "Close",
        accelerator: "CmdOrCtrl+W",
        click: () => closeFocused(),
      },
      // `role: "close"` closes the focused window, including shell-owned ones
      // such as About.
      {
        id: "close_window",
        role: "close",
        label: "Close Window",
        accelerator: "CmdOrCtrl+Shift+W",
      },
      ...(!isMac ? [{ type: "separator" }, ...quitItems] : []),
    ],
  });

  // The Edit roles (Undo/Redo/Cut/Copy/Paste/Select All) carry the platform
  // text-editing shortcuts; hand-rolled here instead of `role: "editMenu"`
  // only so Find… can live where users expect it.
  template.push({
    label: "Edit",
    submenu: [
      { role: "undo" },
      { role: "redo" },
      { type: "separator" },
      { role: "cut" },
      { role: "copy" },
      { role: "paste" },
      ...(isMac ? [{ role: "pasteAndMatchStyle" }] : []),
      { role: "delete" },
      { role: "selectAll" },
      { type: "separator" },
      {
        id: "find",
        label: "Find…",
        accelerator: "CmdOrCtrl+F",
        click: async () => {
          // A find in the page (the composer's, a terminal's, a review's) wins when it claims the
          // key, in the main window or a panel.
          const focused = BrowserWindow.getFocusedWindow();
          const pageClaimed = focused
            ? await focused.webContents.executeJavaScript(pageFindScript(isMac)).catch(() => false)
            : false;
          if (routeFindShortcut(pageClaimed) === "page") return;
          const target = findTargetForShortcut();
          if (target) openFindBar(target);
        },
      },
    ],
  });
  // Standard View roles (Reload/zoom/fullscreen). Developer Tools lives in
  // the opt-in Debug menu, so this menu is identical in normal releases.
  // (The server-selector-v2 toggle lives in the setup pages themselves — the
  // classic page's CLI modal and the V2 page's cog menu — via the
  // omnigent:set-server-selector-v2 IPC, not here.)
  template.push({
    label: "View",
    submenu: [
      {
        id: "reload",
        label: "Reload",
        accelerator: "CmdOrCtrl+R",
        click: () => reloadFocused(),
      },
      { role: "forceReload" },
      { type: "separator" },
      { role: "resetZoom" },
      { role: "zoomIn" },
      { role: "zoomOut" },
      { type: "separator" },
      { role: "togglefullscreen" },
    ],
  });
  template.push({
    label: "Go",
    submenu: [
      {
        id: "go_back",
        label: "Back",
        accelerator: "CmdOrCtrl+[",
        enabled: canRun("go-back"),
        click: () => goInHistory(desktopCommandTarget("go-back"), "go-back"),
      },
      {
        id: "go_forward",
        label: "Forward",
        accelerator: "CmdOrCtrl+]",
        enabled: canRun("go-forward"),
        click: () => goInHistory(desktopCommandTarget("go-forward"), "go-forward"),
      },
      { type: "separator" },
      {
        id: "previous_tab",
        label: "Previous Tab",
        accelerator: "CmdOrCtrl+Shift+[",
        enabled: canRun("previous-tab"),
        click: () => focusAppAndSend("previous-tab"),
      },
      {
        id: "next_tab",
        label: "Next Tab",
        accelerator: "CmdOrCtrl+Shift+]",
        enabled: canRun("next-tab"),
        click: () => focusAppAndSend("next-tab"),
      },
    ],
  });
  template.push({
    label: "Session",
    submenu: [
      {
        id: "toggle_pin_session",
        label: commandState?.sessionPinned ? "Unpin Session" : "Pin Session",
        accelerator: "CmdOrCtrl+Alt+P",
        enabled: canRun("toggle-pin-session"),
        click: () => runCommand("toggle-pin-session"),
      },
      {
        id: "archive_session",
        label: commandState?.sessionArchived ? "Unarchive Session" : "Archive Session",
        accelerator: "CmdOrCtrl+Shift+A",
        enabled: canRun("archive-session"),
        click: () => runCommand("archive-session"),
      },
      {
        id: "fork_session",
        label: "Fork Session…",
        accelerator: "CmdOrCtrl+Alt+F",
        enabled: canRun("fork-session"),
        click: () => runCommand("fork-session"),
      },
    ],
  });
  template.push({
    label: "Server",
    submenu: [
      {
        id: "change_server",
        label: "Change Server…",
        click: () => changeServer(),
      },
      {
        // Shell-owned, so it works whichever web app version the server runs.
        // Enabled only while the focused window's server sign-in is the shell's.
        id: "sign_out_server",
        label: "Sign Out of Server",
        enabled: (() => {
          const win = activeWindow();
          return Boolean(win && canSignOutOfServer(win));
        })(),
        click: () => {
          const win = activeWindow();
          if (win && canSignOutOfServer(win)) void signOutOfServer(win);
        },
      },
      { type: "separator" },
      {
        id: "export_diagnostics",
        label: "Export Diagnostics…",
        click: () => void exportDiagnostics(),
      },
    ],
  });
  // Off macOS the standard Window role adds its own CmdOrCtrl+W Close, which
  // would bypass File → Close's focus-aware routing.
  template.push(
    isMac
      ? { role: "windowMenu" }
      : { label: "Window", submenu: [{ role: "minimize" }, { role: "zoom" }] },
  );
  if (!isMac) {
    template.push({
      label: "Help",
      submenu: [...updateItems, { type: "separator" }, aboutItem],
    });
  }

  // Consolidate developer affordances behind one top-level menu. It is
  // always present in development and can be explicitly enabled in a packaged
  // macOS app through the DeveloperMode user default. Restart to Update stays
  // with the production update items because it is a normal install path.
  if (developerModeEnabled()) {
    /** @type {Electron.MenuItemConstructorOptions[]} */
    const debugSubmenu = [
      {
        id: "debug_authentication",
        label: "Authentication",
        submenu: [
          {
            id: "simulate_session_expiry",
            label: "Simulate Session Expiry",
            click: () => void simulateSessionExpiry(),
          },
          {
            id: "simulate_oauth_token_expiry",
            label: "Simulate OAuth Token Expiry",
            click: () => void changeCachedOAuthToken("access"),
          },
          {
            id: "invalidate_oauth_refresh_token",
            label: "Invalidate Cached Refresh Token",
            click: () => void changeCachedOAuthToken("refresh"),
          },
        ],
      },
      {
        id: "custom_request_headers",
        label: customRequestHeadersMenuLabel(activeCustomRequestHeaders().length),
        click: () => customRequestHeadersWindow.open(activeWindow()),
      },
    ];

    debugSubmenu.push({ type: "separator" }, { role: "toggleDevTools" });

    template.push({ label: "Debug", submenu: debugSubmenu });
  }

  const menu = Menu.buildFromTemplate(template);
  Menu.setApplicationMenu(menu);
}

// ---------------------------------------------------------------------------
// IPC: the preload bridge (window.omnigentDesktop) forwards these from the
// renderer. Kept to the two OS integrations the web app needs.
//
// Trust model: navigation is unrestricted (auth-fronted servers redirect
// through external identity providers), so the preload bridge is reachable
// from pages we never chose to trust. The gate therefore lives HERE: every
// handler verifies the sender frame before acting, making the bridge inert
// on any page that isn't the window's pinned server origin (or, for the
// setup bridge, the bundled setup page itself).
// ---------------------------------------------------------------------------

/**
 * True when an IPC event was sent by the bundled setup page. Compares the
 * sender frame's file:// path against the setup page's path, ignoring any
 * query string (the setup page is loaded with ``?error=…`` / ``?ephemeral=1``
 * variants).
 *
 * @param {Electron.IpcMainInvokeEvent | Electron.IpcMainEvent} event
 * @returns {boolean}
 */
function isSetupPageSender(event) {
  return isSetupPageUrl(event.senderFrame?.url ?? "");
}

/** Shared identity check for selector navigation and its privileged IPC. */
function isSetupPageUrl(rawUrl) {
  let url;
  try {
    url = new URL(rawUrl);
  } catch {
    return false;
  }
  // Compare by origin+pathname, ignoring the query — the setup page is loaded
  // with ?error=…/?url=…/?ephemeral=1 variants, so a full-string match would
  // reject those frames.
  //
  // Dev only: the wizard served over http by its Vite dev server (see
  // loadSetupPage / serverSelectorV2DevUrl). The helper is null in a packaged
  // build, so this can never trust an http origin in prod.
  const devUrl = serverSelectorV2DevUrl();
  if (devUrl) {
    try {
      const dev = new URL(devUrl);
      if (url.origin === dev.origin && url.pathname === dev.pathname) return true;
    } catch {
      // Malformed dev URL — fall through to the file:// check.
    }
  }
  return (
    url.protocol === "file:" &&
    url.hostname === "" &&
    (url.pathname === SETUP_PAGE_URL.pathname ||
      url.pathname === SERVER_SELECTOR_V2_PAGE_URL.pathname)
  );
}

/**
 * True when an IPC event was sent by a page on the sender window's pinned
 * server origin — the only pages allowed to use the privileged desktop
 * bridge (notifications, badge). False for unpinned windows (setup page),
 * unknown windows, and any foreign origin reached via redirect or link.
 *
 * Both the CALLING frame and the window's TOP-LEVEL frame must be on the
 * pinned origin. The calling-frame check alone is not enough: a hostile
 * top-level page can embed the pinned server in an iframe (unless the
 * server sends frame-ancestors), and that iframe is genuinely on the
 * pinned origin — but the page the user is looking at is the attacker's.
 * Privileges flow only when the whole visible page is the server's.
 *
 * @param {Electron.IpcMainInvokeEvent | Electron.IpcMainEvent} event
 * @returns {boolean}
 */
function isPinnedOriginSender(event) {
  const pinned = pinnedOrigin(BrowserWindow.fromWebContents(event.sender));
  if (!pinned) return false;
  if (originOf(event.senderFrame?.url ?? "") !== pinned) return false;
  // event.sender.getURL() is the webContents' main-frame URL.
  return originOf(event.sender.getURL()) === pinned;
}

// ---------------------------------------------------------------------------
// Embedded browser pane
//
// The agent's `browser_*` tools drive a native WebContentsView per conversation,
// positioned over a placeholder the SPA measures. Each window owns its own
// registry; child views stay sandboxed (nodeIntegration:false, contextIsolation
// + sandbox true) and detach — not destroy — on hide.
//
// `omnigent:browser-execute` runs JS via executeJavaScript; exposed to preload
// for the relay's fixed templates only, never a generic agent `evaluate`.
// See preload.js + README.
// ---------------------------------------------------------------------------

/** Deny browser permissions except user-approved local network access. */
function hardenAgentPartition(partition, win, canPrompt, getAnchorBounds) {
  const ses = session.fromPartition(partition);
  return registerBrowserPermissions(ses, {
    canPrompt,
    store: browserPermissionStore,
    showPrompt: (options) =>
      browserPermissionPrompt.show({ parent: win, getAnchorBounds, ...options }),
  });
}

// Electron keeps one webRequest listener per event per session, and a
// conversation's tabs share one partition, so install once per session and let
// the registry attribute each request to its view.
const guardedAgentSessions = new WeakSet();

/** Enforce the agent network policy on documents, subresources, and workers. */
function guardAgentPartitionRequests(partition, registry) {
  const ses = session.fromPartition(partition);
  if (guardedAgentSessions.has(ses)) return;
  guardedAgentSessions.add(ses);
  const filter = {
    urls: ["http://*/*", "https://*/*", "ws://*/*", "wss://*/*"],
  };
  const answer = (decision, callback) =>
    decision.then(
      (cancel) => callback({ cancel }),
      () => callback({ cancel: true }),
    );
  ses.webRequest.onBeforeRequest(filter, (details, callback) =>
    answer(registry.shouldCancelAgentRequest(details, partition), callback),
  );
  ses.webRequest.onBeforeSendHeaders(filter, (details, callback) =>
    callback(registry.agentRequestHeaders(details, partition)),
  );
  ses.webRequest.onHeadersReceived(filter, (details, callback) =>
    answer(registry.shouldCancelAgentResponse(details, partition), callback),
  );
}

/**
 * Main-owned recovery scope for a loopback preview request, excluding the
 * renderer-supplied host match that decides whether this session may ask.
 */
function previewRecoveryTargetForEvent(event, url) {
  const win = BrowserWindow.fromWebContents(event.sender);
  if (
    !isLoopbackPreviewUrl(url) ||
    !isPinnedOriginSender(event) ||
    !win ||
    win.isDestroyed() ||
    !databricksInternalFeaturesEnabled()
  ) {
    return null;
  }
  const target = arcaTarget(windowArcaServerUrl(win));
  if (
    !isDatabricksManagedServerUrl(windows.get(win)?.serverUrl) ||
    !isDatabricksManagedServerUrl(target) ||
    arcaIdentities.get(target)
  ) {
    return null;
  }
  return { win, target };
}

/** A mismatched remembered host additionally requires renderer identification as Arca. */
function arcaPreviewRecoveryContextForEvent(
  event,
  url,
  sourceHostId,
  rememberedArcaHostId,
  sourceIsArcaHost,
) {
  const targetContext = previewRecoveryTargetForEvent(event, url);
  if (
    !targetContext ||
    typeof sourceHostId !== "string" ||
    typeof rememberedArcaHostId !== "string" ||
    (sourceHostId !== rememberedArcaHostId && sourceIsArcaHost !== true)
  ) {
    return null;
  }
  return {
    ...targetContext,
    sourceHostId,
    rememberedMatchesSource: sourceHostId === rememberedArcaHostId,
  };
}

/** Open one shared consent flow and let the requesting agent retry afterward. */
function startArcaPreviewConsentRecovery({ win, target, sourceHostId }) {
  if (pendingPreviewReconnects.has(target)) return;
  pendingPreviewReconnects.add(target);
  void arcaConnectFlow
    .run(win, target, { reason: "preview-reconnect" })
    .then((result) => {
      if (result?.canceled) {
        arcaPreviewDeclinedUntil.set(target, Date.now() + ARCA_PREVIEW_DECLINE_COOLDOWN_MS);
      }
      const captured = arcaIdentities.get(target);
      if (result?.ok && captured?.hostId !== sourceHostId) {
        console.warn("[omnigent] Arca preview recovery captured a different host identity");
      }
      return result;
    })
    .catch((error) => {
      console.warn(`[omnigent] Arca preview recovery failed: ${String(error)}`);
      return { ok: false, error: String(error) };
    })
    .finally(() => {
      pendingPreviewReconnects.delete(target);
    });
}

/**
 * Build the per-conversation WebContentsView registry for a shell window
 * (positions child views in `win.contentView`, pings back via `win.webContents`).
 *
 * @param {BrowserWindow} win The shell window that hosts the browser panes.
 * @returns {ReturnType<typeof createBrowserViewRegistry>}
 */
function createBrowserRegistryForWindow(win) {
  const canPrompt = (wc) =>
    !win.isDestroyed() &&
    win.isVisible() &&
    !win.isMinimized() &&
    !registry.isSuppressed() &&
    registry.get(registry.activeConversationId())?.view.webContents === wc;
  const nativePanes = nativeBrowserTabs
    ? createNativePaneBackend({ win, session, nativeImage, resources: owlResources })
    : null;
  const registry = createBrowserViewRegistry({
    nativePanes,
    WebContentsViewCtor: (opts) => {
      if (BROWSER_VIEW_PRELOAD) opts.webPreferences.preload = BROWSER_VIEW_PRELOAD;
      // Install before construction: Electron otherwise auto-grants requests.
      const policy = hardenAgentPartition(opts.webPreferences.partition, win, canPrompt, () =>
        view.getBounds(),
      );
      const view = new WebContentsView(opts);
      policy.attach(view.webContents);
      if (BROWSER_VIEW_PRELOAD) {
        attachSecurityKeyNotice(view.webContents, {
          canPrompt,
          showPrompt: (options) =>
            browserPermissionPrompt.show({
              parent: win,
              getAnchorBounds: () => view.getBounds(),
              ...options,
            }),
          openExternal: (url) => shell.openExternal(url),
          cookieImport: process.platform === "darwin",
        });
      }
      guardAgentPartitionRequests(opts.webPreferences.partition, registry);
      return view;
    },
    // Resolve and look up proxies through the view's own Chromium session, so
    // the agent checks see what its navigation will use.
    resolveHost: async (hostname, partition) => {
      const { endpoints } = await session.fromPartition(partition).resolveHost(hostname);
      return endpoints.map((endpoint) => endpoint.address);
    },
    resolveProxy: (url, partition) => session.fromPartition(partition).resolveProxy(url),
    onSuppressionChange: (suppressed) => {
      if (suppressed) browserPermissionPrompt.dismiss(win);
      sharedDesignTools().visibilityChanged(win);
    },
    omnigentPorts,
    ownAddresses,
    onRefusedOmnigentPort: (port, source) =>
      console.log(`[omnigent] browser view refused loopback port ${port} (${source})`),
    allowsLocalhost: (context) => {
      if (context?.revoked || win.isDestroyed() || !pinnedOrigin(win)) return false;
      const target = windowArcaServerUrl(win);
      return (
        isArcaAgentContext(arcaIdentities.get(target), context, {
          enabled: databricksInternalFeaturesEnabled(),
          managed:
            isDatabricksManagedServerUrl(windows.get(win)?.serverUrl) &&
            isDatabricksManagedServerUrl(target),
          serverTarget: target,
        }) ||
        (context?.hostIsTrustedRemotePreview === true &&
          isTrustedRemoteContext(
            readTrustedRemoteHosts(loadSettings().trusted_remote_hosts),
            context,
            windows.get(win)?.serverUrl,
          )) ||
        context?.hostIsThisMachine === true ||
        (context?.hostIsSshPreview === true &&
          sshPreviewHosts.allows(windows.get(win)?.serverUrl, context?.sourceHostId))
      );
    },
    createBoundsController: createBrowserViewBoundsController,
    attachToHost: (view) => {
      if (view.nativeBrowserPane) {
        view.setAttached(!reconnectOverlay.isShown(win));
        return;
      }
      win.contentView.addChildView(view);
      reconnectOverlay.raise(win);
      // A design tool's overlay goes back just above its page (below the reconnect overlay).
      sharedDesignTools().viewAttached(win, view);
    },
    detachFromHost: (view) => {
      if (view.nativeBrowserPane) {
        view.setAttached(false);
        return;
      }
      win.contentView.removeChildView(view);
      sharedDesignTools().viewDetached(win, view);
    },
    sendToRenderer: (channel, payload) => {
      if (channel === "browser-host-active-changed") browserPermissionPrompt.dismiss(win);
      try {
        win.webContents.send(channel, payload);
      } catch {
        /* window torn down */
      }
    },
    isHostFocused: () => !win.isDestroyed() && win.isFocused(),
    focusHost: () => {
      if (!win.isDestroyed()) win.webContents.focus();
    },
    // Renderer measures in CSS px; convert to window DIPs using the host
    // webContents zoom factor (Cmd+/Cmd- changes this out from under us).
    getHostZoomFactor: () => {
      try {
        return win.webContents.getZoomFactor();
      } catch {
        return 1;
      }
    },
    copyTextToClipboard: (text) => clipboard.writeText(text),
    openUrlExternal: (url) => void shell.openExternal(url),
    showContextMenu: (items) => {
      Menu.buildFromTemplate(items).popup({ window: win });
    },
  });
  // A reloaded or replaced renderer asks again for the page keys it handles; an older
  // bundle never asks, so pages keep them.
  win.webContents.on("did-start-navigation", (_event, _url, isInPlace, isMainFrame) => {
    if (isMainFrame && !isInPlace) {
      registry.setRecentSessionSwitchSupported(false);
      registry.holdForwardedChords();
      registry.setOpenTabSupported(false);
    }
  });
  // A new document, or an error page, asks for its own keys. A navigation that stopped
  // without one, such as a cancelled reload, left the old renderer, which keeps them.
  win.webContents.on("did-navigate", () => registry.releaseForwardedChords(false));
  win.webContents.on("did-fail-load", (_event, errorCode, _description, _url, isMainFrame) => {
    if (isMainFrame && errorCode !== ERR_ABORTED) registry.releaseForwardedChords(false);
  });
  win.webContents.on("did-stop-loading", () => registry.releaseForwardedChords(true));
  // A crashed renderer can't take the keys it asked for.
  win.webContents.on("render-process-gone", () => registry.setForwardedChords([]));
  return registry;
}

/**
 * Look up the browser-view registry for the window that sent an IPC event.
 * Returns null for unknown windows (torn-down / setup-page senders).
 *
 * @param {Electron.IpcMainInvokeEvent} event
 * @returns {ReturnType<typeof createBrowserViewRegistry> | null}
 */
function browserRegistryForSender(event) {
  const win = BrowserWindow.fromWebContents(event.sender);
  if (!win) return null;
  return windows.get(win)?.browserRegistry ?? null;
}

const WORKSPACE_PICKER_PAGE = path.join(__dirname, "..", "workspace-picker", "index.html");

/**
 * Show the searchable workspace picker (workspace-picker/index.html) as a modal
 * of `parent`, and resolve with the chosen workspace (or null if dismissed).
 * Used for account-scoped logins to choose which workspace to bridge the
 * account token to.
 *
 * @param {Electron.BrowserWindow} parent
 * @param {Array<{workspaceId: string, name: string, fqdn: string}>} workspaces
 * @returns {Promise<{workspaceId: string, name: string, fqdn: string} | null>}
 */
// In-flight workspace pickers, keyed by their window's webContents id. The IPC
// handlers (registered once, in registerWorkspacePickerIpc) dispatch on
// event.sender.id, so concurrent pickers don't collide and a foreign renderer
// (not a picker window) is ignored — it isn't in this map.
const workspacePickers = new Map();

/** Register the workspace-picker IPC once. Handlers look the sender up in
 * workspacePickers, so only the picker that owns a webContents can read its
 * list or resolve it. */
function registerWorkspacePickerIpc() {
  ipcMain.handle(
    "workspacePicker:list",
    (event) => workspacePickers.get(event.sender.id)?.workspaces ?? [],
  );
  ipcMain.on("workspacePicker:choose", (event, workspaceId) => {
    const entry = workspacePickers.get(event.sender.id);
    if (entry) entry.finish(entry.workspaces.find((w) => w.workspaceId === workspaceId) ?? null);
  });
  ipcMain.on("workspacePicker:cancel", (event) =>
    workspacePickers.get(event.sender.id)?.finish(null),
  );
}

function pickWorkspaceForBridge(parent, workspaces, { signal } = {}) {
  signal?.throwIfAborted();
  return new Promise((resolve, reject) => {
    const picker = new BrowserWindow({
      parent,
      modal: true,
      width: 540,
      height: 620,
      resizable: true,
      minimizable: false,
      maximizable: false,
      title: "Select a workspace",
      webPreferences: {
        preload: path.join(__dirname, "workspace_picker_preload.js"),
        contextIsolation: true,
        nodeIntegration: false,
      },
    });

    const id = picker.webContents.id;
    let settled = false;
    const finish = (value, error) => {
      if (settled) return;
      settled = true;
      signal?.removeEventListener("abort", onAbort);
      workspacePickers.delete(id);
      if (!picker.isDestroyed()) picker.close();
      if (error) reject(error);
      else resolve(value);
    };
    const onAbort = () => finish(null, signal.reason);
    workspacePickers.set(id, { workspaces, finish });
    // A closed window (user hit the OS close button) resolves as cancelled.
    picker.on("closed", () => finish(null));

    console.log(
      `[omnigent] databricks workspace picker: showing ${workspaces.length} workspace(s)`,
    );
    signal?.addEventListener("abort", onAbort, { once: true });
    if (signal?.aborted) onAbort();
    else void picker.loadFile(WORKSPACE_PICKER_PAGE).catch((error) => finish(null, error));
  });
}

// A mic click moves focus off the message box and back. macOS refuses Dictation
// ("bottom line input") until it has registered the refocused field.
const SYSTEM_DICTATION_FOCUS_SETTLE_MS = 150;

function registerIpc() {
  registerWorkspacePickerIpc();
  ipcMain.handle("omnigent:is-full-screen", (event) => {
    const win = BrowserWindow.fromWebContents(event.sender);
    return win?.isFullScreen() === true;
  });
  ipcMain.handle("omnigent:cancel-server-connection", (event, requestId) => {
    if (!isSetupPageSender(event))
      throw new Error("Connection cancellation is only available to the setup page");
    const win = BrowserWindow.fromWebContents(event.sender);
    const attempt = win && connectionAttempts.get(win);
    if (typeof requestId !== "string" || !attempt?.pending || attempt.requestId !== requestId)
      return false;
    abortConnectionAttempt(win, "Sign-in cancelled");
    pinWindow(win, null);
    setWindowServerUrl(win, null);
    win.webContents.stop();
    return true;
  });
  ipcMain.handle("omnigent:get-notification-mode", (event) => {
    if (!isPinnedOriginSender(event)) return "when-away";
    return currentNotificationMode();
  });
  const notificationSettings = () => ({
    mode: currentNotificationMode(),
    soundEnabled: notificationSoundEnabled(),
    soundName: currentNotificationSoundName(),
    sounds: systemSoundNames(),
  });
  const requireNotificationSettingsSender = (event) => {
    if (!isPinnedOriginSender(event) || process.platform !== "darwin") {
      throw new Error("Notification settings require a connected macOS window");
    }
  };
  ipcMain.handle("omnigent:get-notification-settings", (event) => {
    if (!isPinnedOriginSender(event) || process.platform !== "darwin") return null;
    return notificationSettings();
  });
  ipcMain.handle("omnigent:set-notification-settings", (event, patch) => {
    requireNotificationSettingsSender(event);
    const allowedKeys = new Set(["mode", "soundEnabled", "soundName"]);
    if (
      !patch ||
      typeof patch !== "object" ||
      Array.isArray(patch) ||
      Object.keys(patch).some((key) => !allowedKeys.has(key)) ||
      (patch.mode !== undefined && !["always", "when-away"].includes(patch.mode)) ||
      (patch.soundEnabled !== undefined && typeof patch.soundEnabled !== "boolean") ||
      (patch.soundName !== undefined && !systemSoundNames().includes(patch.soundName))
    ) {
      throw new Error("Invalid notification settings");
    }
    const settings = loadSettings({ strict: true });
    if (patch.mode !== undefined) settings.notification_mode = patch.mode;
    if (patch.soundEnabled !== undefined) settings.notification_sound_enabled = patch.soundEnabled;
    if (patch.soundName !== undefined) settings.notification_sound_name = patch.soundName;
    saveSettings(settings);
    // Broadcast only after the complete patch is durably saved.
    broadcastNotificationMode(settings.notification_mode === "always" ? "always" : "when-away");
    return notificationSettings();
  });
  ipcMain.handle("omnigent:preview-notification-sound", (event, name) => {
    requireNotificationSettingsSender(event);
    if (!systemSoundNames().includes(name)) throw new Error("Unknown notification sound");
    // An explicit preview works even when notification sounds are disabled.
    playSystemSound(name);
  });
  ipcMain.handle("omnigent:open-notification-settings", (event) => {
    requireNotificationSettingsSender(event);
    return shell.openExternal(
      "x-apple.systempreferences:com.apple.Notifications-Settings.extension",
    );
  });
  // Setup page → persist URL and navigate the SENDING window to it. We target
  // the window that owns the setup page (via its webContents) rather than a
  // global, so connecting from one window doesn't hijack another.
  ipcMain.handle("omnigent:set-server-url", async (event, url, opts) => {
    if (!isSetupPageSender(event)) {
      // A server page must never be able to re-point which server is saved.
      throw new Error("set-server-url is only available to the setup page");
    }
    const win = BrowserWindow.fromWebContents(event.sender);
    if (!win || win.isDestroyed()) throw new Error("Setup window is unavailable");
    const requestId = opts?.requestId;
    if (
      requestId !== undefined &&
      (typeof requestId !== "string" || !/^[a-zA-Z0-9_-]{1,64}$/.test(requestId))
    ) {
      throw new Error("Invalid connection request ID");
    }
    cancelReconnect(win);
    const attempt = beginConnectionAttempt(win, requestId);
    const signal = attempt.controller.signal;
    reportConnectionProgress(win, attempt, "connecting");
    try {
      // A managed choice is already validated and may name a workspace mount;
      // preserve it exactly. The shared expansion is a no-op for paths, while a
      // managed workspace root still gets the normal mount discovery.
      const target = await resolveConnectTarget(url, { signal }); // throws → setup page shows error
      signal.throwIfAborted();

      // Multi-server windows connect without touching the saved server —
      // the connection lives and dies with the window.
      const ephemeral = Boolean(win && windows.get(win)?.ephemeral);
      if (!ephemeral) {
        const settings = loadSettings();
        // The saved default persists immediately even if this load fails:
        // the failure fallback keeps it pre-filled so Connect retries it.
        settings.server_url = target;
        saveSettings(settings);
      }
      const resolvedServerUrl = await loadServerUrl(win, target, undefined, {
        interactive: true,
        attempt,
      });
      // Only a server that actually responded earns a recents slot. Sign-in that
      // moved to another host keeps the pick's name for display.
      if (!ephemeral) {
        const settings = loadSettings();
        rememberRecentServer(settings, resolvedServerUrl);
        const labels = withConnectLabel(
          parseServerLabels(settings.server_labels),
          target,
          resolvedServerUrl,
          settings.recent_servers,
        );
        if (settings.server_labels !== undefined || Object.keys(labels).length > 0) {
          settings.server_labels = labels;
        }
        saveSettings(settings);
      }
      return {};
    } catch (error) {
      if (error.name === "AbortError") return { cancelled: true };
      // The overlay now covers this page and reconnects on its own.
      if (reconnectOverlay.isShown(win)) return { reconnecting: true };
      throw error;
    } finally {
      attempt.pending = false;
    }
  });

  // Setup page → pre-fill the input with any saved URL.
  ipcMain.handle("omnigent:get-server-url", (event) => {
    if (!isSetupPageSender(event)) {
      throw new Error("get-server-url is only available to the setup page");
    }
    const settings = loadSettings();
    return (
      serverLabel(parseServerLabels(settings.server_labels), settings.server_url) ??
      settings.server_url ??
      null
    );
  });

  // Setup page → recently-connected servers, most recent first, for the
  // quick-pick list under the URL form.
  ipcMain.handle("omnigent:get-recent-servers", (event) => {
    if (!isSetupPageSender(event)) {
      throw new Error("get-recent-servers is only available to the setup page");
    }
    return setupPageRecents(loadSettings());
  });

  // Setup page → drop one recent server from settings.json. Returns the
  // remaining recents (managed-excluded), matching get-recent-servers, so the
  // page can reconcile its list.
  ipcMain.handle("omnigent:forget-recent-server", (event, url) => {
    if (!isSetupPageSender(event)) {
      throw new Error("forget-recent-server is only available to the setup page");
    }
    const settings = loadSettings();
    const labels = parseServerLabels(settings.server_labels);
    // The page may list a recent as its picked URL (see setupPageRecents).
    const remaining = normalizeRecentServers(settings.recent_servers).filter(
      (u) => u !== url && normalizeRecentServers([serverLabel(labels, u) ?? u])[0] !== url,
    );
    settings.recent_servers = remaining;
    const listed = new Set(remaining.map(originOf));
    if (settings.server_labels !== undefined) {
      settings.server_labels = Object.fromEntries(
        Object.entries(labels).filter(([origin]) => listed.has(origin)),
      );
    }
    if (settings.server_names !== undefined) {
      settings.server_names = Object.fromEntries(
        Object.entries(storedServerNames(settings)).filter(([origin]) => listed.has(origin)),
      );
    }
    saveSettings(settings);
    return setupPageRecents(settings);
  });

  // Setup page → reachability/validity probe for a server the user just added.
  // Advisory only (never gates Join): resolves one of
  //   "ok"        — responded and looks like an Omnigent server (has the manifest)
  //   "reachable" — responded, but the manifest is absent (old/unknown server)
  //   "unreachable" — no response (network error / timeout / bad URL)
  ipcMain.handle("omnigent:check-server", async (event, url) => {
    if (!isSetupPageSender(event)) {
      throw new Error("check-server is only available to the setup page");
    }
    let origin;
    try {
      origin = new URL(normalizeUrl(url)).origin;
    } catch {
      return { status: "unreachable" };
    }
    // Manifest present → definitively an Omnigent server.
    const manifest = await fetchServerManifest(origin);
    if (manifest.manifestVersion >= 1) return { status: "ok" };
    // No manifest: distinguish "host answered" from "nothing there" with a
    // liveness fetch (any HTTP response counts as reachable). Short timeout;
    // a 4xx/5xx still means something is listening.
    try {
      await fetch(origin, { redirect: "manual", signal: AbortSignal.timeout(3000) });
      return { status: "reachable" };
    } catch {
      return { status: "unreachable" };
    }
  });

  // Setup page → toggle the revamped server selector (settings.server_selector_v2)
  // and reload the sending window to the chosen page. Both setup pages drive
  // this: the classic page's CLI modal switches TO the new one, the V2 page's
  // cog menu switches back. No-op when the env var forces the choice.
  ipcMain.handle("omnigent:set-server-selector-v2", (event, enabled) => {
    if (!isSetupPageSender(event)) {
      throw new Error("set-server-selector-v2 is only available to the setup page");
    }
    if (serverSelectorV2EnvForced()) return; // env wins; can't be toggled off
    const settings = loadSettings();
    settings.server_selector_v2 = enabled === true;
    saveSettings(settings);
    const win = BrowserWindow.fromWebContents(event.sender);
    if (win && !win.isDestroyed()) void loadSetupPage(win);
  });

  // Setup page → organization-provided server choices from macOS Managed
  // Preferences. Re-read on every request so policy removal is never copied
  // into or masked by settings.json.
  ipcMain.handle("omnigent:get-managed-servers", (event) => {
    if (!isSetupPageSender(event)) {
      throw new Error("get-managed-servers is only available to the setup page");
    }
    return managedServerUrls();
  });

  // Setup page → names servers gave themselves (origin → name), display only.
  ipcMain.handle("omnigent:get-server-names", (event) => {
    if (!isSetupPageSender(event)) {
      throw new Error("get-server-names is only available to the setup page");
    }
    return storedServerNames(loadSettings());
  });

  // Setup page → display names for those servers (server URL → name).
  ipcMain.handle("omnigent:get-managed-server-names", (event) => {
    if (!isSetupPageSender(event)) {
      throw new Error("get-managed-server-names is only available to the setup page");
    }
    return managedServerNames();
  });

  // Setup page → capabilities that gate wizard chrome. `v2Forced` means the env
  // var pins the selector on, so "Switch to legacy" can't take effect and the
  // menu item is disabled. `connectedBefore` (returning user) reads the raw
  // recents, which — unlike get-recent-servers — still count managed presets.
  ipcMain.handle("omnigent:get-setup-capabilities", (event) => {
    if (!isSetupPageSender(event)) {
      throw new Error("get-setup-capabilities is only available to the setup page");
    }
    return {
      v2Forced: serverSelectorV2EnvForced(),
      connectedBefore: normalizeRecentServers(loadSettings().recent_servers).length > 0,
    };
  });

  // Setup page → runners the onboarding step offers for `url`: the remote
  // environment behind the host picker's gate plus its CLI; `bundledCli` means
  // the host CLI brings its own Omnigent, so onboarding skips the install.
  ipcMain.handle("omnigent:get-runner-options", (event, url) => {
    if (!isSetupPageSender(event)) {
      throw new Error("get-runner-options is only available to the setup page");
    }
    const internal =
      typeof url === "string" &&
      databricksInternalFeaturesEnabled() &&
      isDatabricksManagedServerUrl(url);
    return { remote: internal && arca.resolveArcaPath() !== null, bundledCli: internal };
  });

  // In-flight onboarding runner connects, per setup window, so Cancel can stop one.
  const runnerConnects = new Map();
  ipcMain.handle("omnigent:cancel-runner-connect", (event) => {
    if (!isSetupPageSender(event)) {
      throw new Error("cancel-runner-connect is only available to the setup page");
    }
    const controller = runnerConnects.get(event.sender);
    controller?.abort();
    return controller !== undefined;
  });

  // Setup page → connect the runner picked in onboarding to `url`, streaming
  // output, before the window opens the server. The Install click on this
  // bundled page is the user's consent, so no enrollment dialog here.
  ipcMain.handle("omnigent:connect-runner", async (event, url, runner) => {
    if (!isSetupPageSender(event)) {
      throw new Error("connect-runner is only available to the setup page");
    }
    if (runner !== "local" && runner !== "remote") throw new TypeError("unknown runner");
    if (typeof url !== "string") throw new TypeError("connect-runner requires a URL string");
    // One attempt per window; Cancel, a newer attempt, or closing the window aborts it.
    runnerConnects.get(event.sender)?.abort();
    const controller = new AbortController();
    runnerConnects.set(event.sender, controller);
    const abortOnClose = () => controller.abort();
    event.sender.once("destroyed", abortOnClose);
    try {
      return await connectRunnerAttempt(event, url, runner, controller.signal);
    } finally {
      event.sender.removeListener("destroyed", abortOnClose);
      if (runnerConnects.get(event.sender) === controller) runnerConnects.delete(event.sender);
    }
  });

  async function connectRunnerAttempt(event, url, runner, signal) {
    const canceled = { ok: false, canceled: true };
    let target;
    try {
      target = await resolveConnectTarget(url, { signal });
    } catch (error) {
      if (signal.aborted) return canceled;
      throw error;
    }
    // Resolving can probe the network; don't start anything for a stopped attempt.
    if (signal.aborted || event.sender.isDestroyed()) return canceled;
    const log = (line) => {
      if (signal.aborted) return;
      try {
        event.sender.send("omnigent:runner-connect-log", { line });
      } catch {
        /* window torn down mid-connect */
      }
    };
    if (runner === "remote") {
      if (!databricksInternalFeaturesEnabled() || !isDatabricksManagedServerUrl(target)) {
        return { ok: false, error: "A remote environment isn't available for this server." };
      }
      const result = await connectOnboardingArca(target, log, event.sender);
      if (signal.aborted) return canceled;
      if (result.ok) rememberOnboardingRunner(target, runner);
      return result;
    }
    const cliCommand = hostCliCommand(target);
    if (!cliCommand) {
      const missingCli = missingHostCliErrorParts(target);
      return {
        ok: false,
        error: `${missingCli.errorMessage} ${missingCli.errorAction}`,
        ...missingCli,
      };
    }
    log(`$ ${omnigentCli.cliCommandParts(cliCommand).displayName} host --server ${target}`);
    log("Signing in to the server if needed…");
    const auth = await serverManager.ensureServerAuth(cliCommand, target, {
      onLogin: () => log("If a browser window opens, finish signing in there."),
      signal,
    });
    if (auth.canceled || signal.aborted) return canceled;
    if (!auth.ok) {
      return {
        ok: false,
        error: auth.error,
        ...(auth.errorMessage ? { errorMessage: auth.errorMessage } : {}),
        ...(auth.errorAction ? { errorAction: auth.errorAction } : {}),
      };
    }
    // Close out the sign-in lines so the log never ends on a stale prompt.
    log("Signed in. Connecting this laptop to the server…");
    const result = await serverManager.ensureHostConnected(cliCommand, target);
    broadcastHostStatus();
    // The host connect itself can't be stopped, but a stopped attempt isn't recorded.
    if (signal.aborted) return canceled;
    if (result.ok) {
      log("Connected this laptop.");
      rememberOnboardingRunner(target, runner);
    }
    return { ok: result.ok, error: result.error };
  }

  ipcMain.handle("omnigent:copy-setup-text", (event, text) => {
    if (!isSetupPageSender(event)) {
      throw new Error("copy-setup-text is only available to the setup page");
    }
    if (typeof text !== "string") {
      throw new TypeError("copy-setup-text requires a string");
    }
    // Async since Electron 44; returning it lets the page report a failed copy.
    return clipboard.writeText(text);
  });

  // SPA server picker → the sender window's pinned origin plus the persisted
  // recent-servers list, so the picker can render "current server" and the
  // switch targets. Foreign pages get null (nothing to fingerprint).
  ipcMain.handle("omnigent:get-server-picker", (event) => {
    if (!isPinnedOriginSender(event)) {
      console.warn("[omnigent] get-server-picker from untrusted sender dropped");
      return null;
    }
    const win = BrowserWindow.fromWebContents(event.sender);
    const managedServers = managedServerUrls();
    const settings = loadSettings();
    const recents = excludingManagedServers(settings.recent_servers, managedServers);
    const labels = parseServerLabels(settings.server_labels);
    // isPinnedOriginSender guarantees the sender window is tracked.
    const { origin } = windows.get(win);
    return {
      currentOrigin: origin,
      // The shell owns this server's sign-in, so the picker can offer Sign out.
      canSignOut: canSignOutOfServer(win),
      // The URL the user picked when sign-in moved to this host, for display.
      currentServer: serverLabel(labels, origin),
      managedServers,
      managedServerNames: managedServerNames(),
      // Names servers gave themselves, origin → name. Display only.
      serverNames: storedServerNames(settings),
      recentServers: recents,
      recentLabels: Object.fromEntries(
        recents.flatMap((url) => {
          const label = serverLabel(labels, url);
          return label === null ? [] : [[url, label]];
        }),
      ),
      // The connected server's manifest, forwarded so the SPA branches on the
      // same document the shell did rather than re-fetching it (and so an
      // older shell, which simply omits this field, is detectable as absent —
      // see nativeBridge's `serverManifest` handling).
      serverManifest: windowServerManifest(win),
    };
  });

  // SPA server picker → sign the SENDING window's server out. Only its own
  // pinned page may ask; the shell decides what signing out means.
  ipcMain.handle("omnigent:sign-out-of-server", async (event) => {
    if (!isPinnedOriginSender(event)) {
      throw new Error("sign-out-of-server is only available to a connected server page");
    }
    return signOutOfServer(BrowserWindow.fromWebContents(event.sender));
  });

  // SPA title-bar server picker → re-point the SENDING window to another
  // server. Only URLs in the persisted recent list or the current managed list
  // are accepted: pinning is a privilege grant (notifications, badge, protocol
  // grants), so a server page must never choose an arbitrary origin.
  ipcMain.handle("omnigent:switch-server", (event, url) => {
    if (!isPinnedOriginSender(event)) {
      throw new Error("switch-server is only available to a connected server page");
    }
    const recents = loadSettings().recent_servers;
    const knownRecent = Array.isArray(recents) && recents.includes(url);
    const knownManaged = managedServerUrls().includes(url);
    if (!knownRecent && !knownManaged) {
      throw new Error("switch-server target must be a recent or managed server");
    }
    const win = BrowserWindow.fromWebContents(event.sender);
    const ephemeral = Boolean(win && windows.get(win)?.ephemeral);
    if (!ephemeral) {
      const settings = loadSettings();
      settings.server_url = url;
      saveSettings(settings);
    }
    if (win) {
      loadServerUrl(win, url)
        .then(() => {
          if (ephemeral) return;
          const settings = loadSettings();
          rememberRecentServer(settings, url); // bump to head of the recents
          saveSettings(settings);
        })
        .catch(() => {
          // Load failure falls back via did-fail-load → setup page w/ error.
        });
    }
  });

  // SPA title-bar server picker → "connect to new server": return the
  // SENDING window to the bundled setup page. Unlike Change Server… this
  // keeps the saved default server (connecting from setup overwrites it
  // only when the user actually submits a URL).
  ipcMain.on("omnigent:open-server-setup", (event) => {
    if (!isPinnedOriginSender(event)) {
      console.warn("[omnigent] open-server-setup from untrusted sender dropped");
      return;
    }
    const win = BrowserWindow.fromWebContents(event.sender);
    if (!win) return;
    const ephemeral = windows.get(win)?.ephemeral === true;
    pinWindow(win, null); // back on the setup page → no trusted origin
    setWindowServerUrl(win, null);
    // "Connect to new server…" from a connected window goes straight to the
    // server list, skipping the landing/mode intro (that's for first run).
    const params = new URLSearchParams({ step: "server" });
    if (ephemeral) params.set("ephemeral", "1");
    void loadSetupPage(win, params.toString());
  });

  // Find bar → run/continue a search in its parent window. Empty text
  // clears the highlight and zeroes the counter (findInPage rejects empty
  // queries, so it never reaches it).
  ipcMain.on("omnigent:find-query", (event, params) => {
    if (!isFindBarSender(event)) {
      console.warn("[omnigent] find-query from untrusted sender dropped");
      return;
    }
    const target = findBarTarget(event);
    if (!target || target.isDestroyed()) return;
    const text = String(params?.text ?? "");
    if (text === "") {
      target.webContents.stopFindInPage("clearSelection");
      event.sender.send("omnigent:find-result", { active: 0, matches: 0 });
      return;
    }
    target.webContents.findInPage(text, {
      forward: params?.forward !== false,
      findNext: params?.findNext === true,
    });
  });

  // Find bar → dismiss itself (Esc / ✕). Cleanup (stop search, refocus the
  // parent) lives in the bar's "closed" handler in openFindBar.
  ipcMain.on("omnigent:find-close", (event) => {
    if (!isFindBarSender(event)) {
      console.warn("[omnigent] find-close from untrusted sender dropped");
      return;
    }
    const bar = BrowserWindow.fromWebContents(event.sender);
    if (bar && !bar.isDestroyed()) bar.close();
  });

  // Which native menu commands the SPA can act on right now, plus the open
  // session's pin/archive state for the Session menu labels.
  ipcMain.on("omnigent:set-desktop-command-state", (event, state) => {
    if (!isPinnedOriginSender(event)) return;
    const win = BrowserWindow.fromWebContents(event.sender);
    const previous = windows.get(win).desktopCommands;
    const next = sanitizeDesktopCommandState(state);
    windows.get(win).desktopCommands = next;
    // A report that only moves pick-list focus leaves the menu as it is.
    if (menuStateChanged(previous, next) && BrowserWindow.getFocusedWindow() === win) buildMenu();
  });

  // The conversation this window's page has loaded for its signed-in user. A
  // browser's hand-off waits for this rather than for the address alone.
  ipcMain.on("omnigent:conversation-shown", (event, conversationId) => {
    if (!isPinnedOriginSender(event)) return;
    const state = windows.get(BrowserWindow.fromWebContents(event.sender));
    if (state)
      state.shownConversationId = typeof conversationId === "string" ? conversationId : null;
  });

  // Close (⌘W) on the new-session page, once the page's own dialog confirmed it.
  ipcMain.handle("omnigent:close-window", (event) => {
    if (!isPinnedOriginSender(event)) return false;
    BrowserWindow.fromWebContents(event.sender)?.close();
    return true;
  });

  // "Open in new window": the session in its own window on the sender's server. The server
  // comes from main's window state, never the page; a session already popped out comes forward.
  ipcMain.handle("omnigent:open-session-window", (event, sessionId) => {
    if (!isPinnedOriginSender(event)) return false;
    const routePath = sessionWindowPath(sessionId);
    const state = windows.get(BrowserWindow.fromWebContents(event.sender));
    if (routePath === null || !state?.serverUrl) return false;
    const existing = findSessionWindow(windows, { serverUrl: state.serverUrl, sessionId });
    if (existing) {
      focusAndRestore(existing);
      return true;
    }
    createWindow(undefined, {
      serverUrl: state.serverUrl,
      path: routePath,
      ephemeral: state.ephemeral === true,
      sessionWindowId: sessionId,
    });
    return true;
  });

  // Quit (⌘Q), once the page's own dialog confirmed it.
  ipcMain.handle("omnigent:confirm-quit", (event, options) => {
    if (!isPinnedOriginSender(event)) return false;
    quitConfirmation.confirmQuit({ dontAskAgain: options?.dontAskAgain === true });
    return true;
  });

  // Composer mic on macOS when the server has no dictation: the same action as
  // Edit > Start Dictation…, which types into the focused field. The page has
  // focused its message box; focusing the page too takes native focus back
  // from an embedded browser view.
  ipcMain.handle("omnigent:start-system-dictation", async (event) => {
    if (process.platform !== "darwin" || !isPinnedOriginSender(event)) return false;
    const win = BrowserWindow.fromWebContents(event.sender);
    const focused = () => !win.isDestroyed() && BrowserWindow.getFocusedWindow() === win;
    if (!win || !focused()) return false;
    win.webContents.focus();
    await new Promise((resolve) => {
      setTimeout(resolve, SYSTEM_DICTATION_FOCUS_SETTLE_MS);
    });
    // Dictation types into the key window, so don't start it if the user switched away.
    if (!focused()) return false;
    Menu.sendActionToFirstResponder("startDictation:");
    return true;
  });

  // Settings → "Show Omnigent from anywhere" and the New Agent panel's shortcut, by id.
  const requireSettingsShortcut = (id) => {
    const shortcut = settingsShortcut(id);
    if (!shortcut) throw new Error(`Unknown global shortcut: ${id}`);
    return shortcut;
  };
  ipcMain.handle("omnigent:get-global-shortcut", (event, id) => {
    if (!isPinnedOriginSender(event)) {
      throw new Error("get-global-shortcut is only available to a connected server page");
    }
    const shortcut = requireSettingsShortcut(id);
    // Opening Settings is the user's cue to retry a chord another app may have released.
    shortcut.refresh();
    return shortcut.current();
  });
  ipcMain.handle("omnigent:set-global-shortcut", (event, setting, id = "show") => {
    if (!isPinnedOriginSender(event)) {
      throw new Error("set-global-shortcut is only available to a connected server page");
    }
    const shortcut = requireSettingsShortcut(id);
    const win = BrowserWindow.fromWebContents(event.sender);
    return shortcut.set(setting, (accelerator) => confirmGlobalShortcut(win, accelerator, id));
  });
  // The Settings recorder takes the next chord here, ahead of the page's shortcuts and the menu.
  ipcMain.handle("omnigent:record-global-shortcut", (event, id) => {
    if (!isPinnedOriginSender(event)) {
      throw new Error("record-global-shortcut is only available to a connected server page");
    }
    const shortcut = requireSettingsShortcut(id);
    // Each shortcut ends only its own recording, so end them all before this one takes the keys.
    for (const other of Object.values(globalShortcuts)) other.cancelRecording();
    return shortcut.record(event.sender);
  });
  ipcMain.handle("omnigent:cancel-global-shortcut-recording", (event) => {
    if (!isPinnedOriginSender(event)) return false;
    for (const shortcut of Object.values(globalShortcuts)) shortcut.cancelRecording();
    return true;
  });

  // Settings → "Widen window when opening the right sidebar", and the page's reports of that
  // sidebar opening and closing, which resize only the reporting window.
  ipcMain.handle("omnigent:get-right-sidebar-widens-window", (event) => {
    if (!isPinnedOriginSender(event)) {
      throw new Error(
        "get-right-sidebar-widens-window is only available to a connected server page",
      );
    }
    return rightSidebarWindow.enabled();
  });
  ipcMain.handle("omnigent:set-right-sidebar-widens-window", (event, enabled) => {
    if (!isPinnedOriginSender(event)) {
      throw new Error(
        "set-right-sidebar-widens-window is only available to a connected server page",
      );
    }
    return rightSidebarWindow.setEnabled(enabled === true);
  });
  ipcMain.on("omnigent:right-sidebar-visibility", (event, report) => {
    const win = BrowserWindow.fromWebContents(event.sender);
    if (!isPinnedOriginSender(event) || !isMainWindow(win)) return;
    // Only the window's own page speaks for its sidebar, not a frame inside it.
    if (event.senderFrame !== event.sender.mainFrame) return;
    if (report?.reset === true) rightSidebarWindow.forget(win);
    else if (report?.open === true) rightSidebarWindow.opened(win, report.width);
    else if (report?.open === false) rightSidebarWindow.closed(win);
  });

  // A main window's document can render the floating panel for its server, until it's replaced.
  ipcMain.on("omnigent:floating-composer:announce", (event, version) => {
    const win = BrowserWindow.fromWebContents(event.sender);
    if (!isPinnedOriginSender(event) || !isMainWindow(win) || version !== 1) return;
    // Only the window's top document, showing its own server's app, speaks for that server.
    if (event.senderFrame !== event.sender.mainFrame || serverPageShown(win) !== "app") return;
    const serverUrl = windows.get(win).serverUrl;
    const contents = win.webContents;
    const hadSupport = floatingComposerSupport.any();
    if (!floatingComposerSupport.announce(contents.id, serverUrl)) return;
    // A new announcement means a reload finished, so the panel built ahead stays.
    clearTimeout(floatingComposerReleases.get(serverUrl));
    floatingComposerReleases.delete(serverUrl);
    // Support ends with this document: when another one commits, or its renderer goes away.
    const revoke = () => {
      contents.removeListener("did-navigate", revoke);
      contents.removeListener("render-process-gone", revoke);
      contents.removeListener("destroyed", revoke);
      floatingComposerSupport.revoke(contents.id);
      // The document is replaced or gone: its shown notes leave with it, and queued ones wait.
      floatingLaunchNotes.forgetDocument(contents);
      // A panel built ahead goes once its server has had no supporting page for a while; a
      // reload announces again within moments, which calls the release off.
      if (!floatingComposerSupport.serves(serverUrl)) {
        clearTimeout(floatingComposerReleases.get(serverUrl));
        const release = setTimeout(() => {
          floatingComposerReleases.delete(serverUrl);
          floatingComposerController?.releaseUnshown(serverUrl);
        }, FLOATING_COMPOSER_PRELOAD_DELAY_MS);
        release.unref?.();
        floatingComposerReleases.set(serverUrl, release);
      }
      if (!floatingComposerSupport.any()) applyFloatingComposerShortcut();
    };
    contents.on("did-navigate", revoke);
    contents.on("render-process-gone", revoke);
    contents.on("destroyed", revoke);
    if (!hadSupport) applyFloatingComposerShortcut();
    floatingComposerPreloader.schedule();
  });

  // From the panel: its composer rendered, so an open shows it at once.
  ipcMain.on("omnigent:floating-composer:ready", (event) => {
    const panel = BrowserWindow.fromWebContents(event.sender);
    if (!isPinnedOriginSender(event) || !floatingComposerController?.isPanel(panel)) return;
    // Only the panel's own top document, still on its panel page, speaks for it.
    if (event.senderFrame !== event.sender.mainFrame || serverPageShown(panel) !== "panel") return;
    floatingComposerController.markReady(panel);
  });

  // From the panel: put it away, keeping its draft; the keyboard goes back to the app it had.
  ipcMain.on("omnigent:floating-composer:dismiss", (event) => {
    const panel = BrowserWindow.fromWebContents(event.sender);
    if (!isPinnedOriginSender(event) || !floatingComposerController?.isPanel(panel)) return;
    floatingComposerController.hide(panel);
  });

  // From the panel: while its native file picker is open, focusing a main window keeps it up.
  ipcMain.on("omnigent:floating-composer:file-picker", (event, state) => {
    const panel = BrowserWindow.fromWebContents(event.sender);
    if (!isPinnedOriginSender(event) || !floatingComposerController?.isPanel(panel)) return;
    if (state === "open") floatingComposerController.filePickerOpened(panel);
    else floatingComposerController.filePickerClosed(panel);
  });

  // From the panel: a session it launched, or an app page it links to, in a main window of its
  // server. A launch's note shows its message there; the panel posts the message itself.
  ipcMain.handle(
    "omnigent:floating-composer:open-in-main-window",
    (event, routePath, _retiredMessage, launchNote) => {
      const panel = BrowserWindow.fromWebContents(event.sender);
      if (!isPinnedOriginSender(event) || !floatingComposerController?.isPanel(panel)) {
        return { ok: false, error: "not-composer" };
      }
      const sessionPath = floatingComposerSessionPath(routePath);
      const openPath = sessionPath ?? floatingComposerAppPagePath(routePath);
      if (openPath === null) return { ok: false, error: "bad-path" };
      // Bound by main when it built the panel; never taken from the page.
      const serverUrl = floatingComposerController.serverUrlFor(panel);
      // Only a window showing its server's app hears the route, not one on setup or sign-in.
      const target = appWindowOfServer(serverUrl);
      // A window still connecting would drop the route when its page loads; the panel stays.
      if (target && connectionAttempts.get(target)?.pending === true) {
        return { ok: false, error: "window-loading" };
      }
      const note =
        sessionPath === null
          ? null
          : floatingComposerLaunchNote(launchNote, sessionPath.slice("/c/".length));
      // A launched session or a linked page comes forward, over the app the user was in.
      if (target) {
        // Sent to the same webContents before the route, so the note is in place when it opens.
        if (note !== null)
          floatingLaunchNotes.deliver(target.webContents, note, serverUrl, event.sender);
        sendOpenPath(target, openPath);
        focusAndRestore(target);
      } else {
        const win = createWindow(undefined, { serverUrl, path: openPath });
        if (note !== null)
          floatingLaunchNotes.deliver(win.webContents, note, serverUrl, event.sender);
      }
      // focusAndRestore already brought the app forward on macOS.
      if (!target || process.platform !== "darwin") app.focus({ steal: true });
      // After a launch the next open starts at the default placement again.
      floatingComposerController.hide(panel, { resetFrame: sessionPath !== null });
      return { ok: true };
    },
  );

  // From a main window's top document: whether it shows the launch notes sent to its server.
  // Its unsubscribe sends false.
  ipcMain.on("omnigent:floating-composer:launch-notes", (event, subscribed) => {
    const win = BrowserWindow.fromWebContents(event.sender);
    if (!isPinnedOriginSender(event) || !isMainWindow(win)) return;
    if (event.senderFrame !== event.sender.mainFrame) return;
    if (subscribed !== true) floatingLaunchNotes.forgetTaker(event.sender);
    else if (floatingComposerSupport.supports(event.sender.id, windows.get(win).serverUrl)) {
      floatingLaunchNotes.addTaker(event.sender, windows.get(win).serverUrl);
    }
  });

  // From the panel: its launch gave up on the message, so the note leaves the window holding it.
  ipcMain.on("omnigent:floating-composer:launch-note-withdraw", (event, withdrawal) => {
    const panel = BrowserWindow.fromWebContents(event.sender);
    if (!isPinnedOriginSender(event) || !floatingComposerController?.isPanel(panel)) return;
    const { sessionId, stableId } = withdrawal ?? {};
    if (typeof sessionId === "string" && typeof stableId === "string") {
      floatingLaunchNotes.withdraw(sessionId, stableId, event.sender);
    }
  });

  // From the panel: its message was posted, so the copy takes the note's place.
  ipcMain.on("omnigent:floating-composer:launch-note-settle", (event, settlement) => {
    const panel = BrowserWindow.fromWebContents(event.sender);
    if (!isPinnedOriginSender(event) || !floatingComposerController?.isPanel(panel)) return;
    const { sessionId, stableId } = settlement ?? {};
    if (typeof sessionId === "string" && typeof stableId === "string") {
      floatingLaunchNotes.settle(sessionId, stableId, event.sender);
    }
  });

  // Dock/taskbar badge. Each window's SPA reports ITS unread count; the
  // app-wide badge shown is the sum across windows (see updateBadge), so two
  // windows on different servers don't clobber each other's counts.
  ipcMain.on("omnigent:set-badge-count", (event, count) => {
    if (!isPinnedOriginSender(event)) {
      console.warn("[omnigent] set-badge-count from untrusted sender dropped");
      return;
    }
    // isPinnedOriginSender guarantees the sender window is tracked.
    const state = windows.get(BrowserWindow.fromWebContents(event.sender));
    state.badgeCount = typeof count === "number" && count > 0 ? Math.floor(count) : 0;
    updateBadge();
  });

  // OS notification via the main-process Notification API. Clicking focuses
  // the app window (the useful default). Resolves true when shown.
  //
  // Electron requests foreground presentation on macOS, so native banners can
  // appear while the app is frontmost (including the active conversation in
  // Always mode). Dock bounce/taskbar flash only provide attention while unfocused.
  ipcMain.handle("omnigent:notify", (event, params) => {
    if (!isPinnedOriginSender(event)) {
      // The contract is "resolves false when not shown" — a foreign page
      // gets a quiet false, not an exception it could fingerprint.
      console.warn("[omnigent] notify from untrusted sender dropped");
      return false;
    }
    if (!Notification.isSupported()) return false;
    // With windows pinned to more than one server (multi-server),
    // prefix the firing server's hostname so alerts are attributable.
    let title = String(params?.title ?? "");
    if (multipleServersActive()) {
      const origin = pinnedOrigin(BrowserWindow.fromWebContents(event.sender));
      // isPinnedOriginSender above guarantees a pinned, parseable origin.
      title = `[${serverDisplayName(origin)}] ${title}`;
    }
    // On macOS, silence the toast and play the selected sound via afplay after
    // show(), avoiding duplicate audio. Elsewhere, use the OS default sound
    // gated on the same enable switch.
    const isMac = process.platform === "darwin";
    const soundOn = notificationSoundEnabled();
    const notification = new Notification({
      title,
      body: String(params?.body ?? ""),
      silent: isMac ? true : !soundOn,
    });
    // In-app path the SPA wants opened on click (e.g. "/c/conv_abc"). Captured
    // here so the click handler can tell the renderer where to route.
    const navigatePath = typeof params?.navigatePath === "string" ? params.navigatePath : "";
    // Focus the window that fired the notification (so a click lands on the
    // right one in a multi-window setup), falling back to any open window.
    notification.on("click", () => {
      retainedNotifications.delete(notification);
      const win = BrowserWindow.fromWebContents(event.sender) ?? activeWindow();
      if (win) {
        if (win.isMinimized()) win.restore();
        win.focus();
      }
      // Route only the originating window (it owns that conversation's state).
      // isDestroyed() and send() aren't atomic — the window can close between
      // them — so the try/catch absorbs the benign "Object has been destroyed"
      // throw instead of crashing the main process from this async callback.
      if (navigatePath && !event.sender.isDestroyed()) {
        try {
          event.sender.send("omnigent:notification-activated", navigatePath);
        } catch {
          // Sender went away after the notification was posted; nothing to do.
        }
      }
    });
    notification.on("failed", () => retainedNotifications.delete(notification));
    retainedNotifications.add(notification);
    if (retainedNotifications.size > MAX_RETAINED_NOTIFICATIONS) {
      retainedNotifications.delete(retainedNotifications.values().next().value);
    }
    notification.show();
    signalForeground();
    // Foreground + background audible cue on macOS: play the user's chosen
    // system sound. We muted the toast's own sound above, so this is the one
    // and only sound. Throttled per session so a chunked/flapping response
    // sounds once, not once per intermediate notification.
    if (isMac && soundOn && shouldPlayNotificationSound(navigatePath || title)) {
      playSystemSound(currentNotificationSoundName());
    }
    return true;
  });

  // -------------------------------------------------------------------------
  // Server management — CLI detection, local server, and host connection.
  //
  // Setup-page handlers (CLI detection, path config, start-locally) gate on
  // isSetupPageSender. The SPA can READ host status and REQUEST host control
  // (gated on isPinnedOriginSender), but enrolling this machine as a runner is
  // privileged — start/restart additionally require native, main-process user
  // consent (confirmHostEnrollment), since the pinned-origin gate proves the
  // caller is the server's page, not that the user asked.
  // -------------------------------------------------------------------------

  // Setup page → is the `omnigent` CLI installed and runnable? Includes the
  // resolved path, version, and the install one-liner to show when missing.
  ipcMain.handle("omnigent:get-cli-status", async (event) => {
    if (!isSetupPageSender(event)) {
      throw new Error("get-cli-status is only available to the setup page");
    }
    // Concurrent: the setup page holds its first paint on this.
    const [status, localServerRunning] = await Promise.all([
      omnigentCli.getCliStatus(loadSettings().omnigent_path),
      omnigentCli.localServerRunningForSetup(resolvedCliPath()),
    ]);
    return {
      ...status,
      customizationDisabled: databricksInternalFeaturesEnabled(),
      // In-app install is macOS-only; the renderer must not route connect/local
      // through an install step on platforms where it can't run.
      installSupported: process.platform === "darwin",
      // start-local's own reuse test, so "Open" vs "Start Omnigent" matches it.
      localServerRunning,
    };
  });

  // Setup page → set an explicit path to the `omnigent` binary. Persisted only
  // when that exact path validates as a runnable omnigent (so a typo doesn't
  // silently mask a working PATH lookup). Returns the resulting CLI status plus
  // whether the configured path was accepted.
  ipcMain.handle("omnigent:set-cli-path", async (event, configuredPath) => {
    if (!isSetupPageSender(event)) {
      throw new Error("set-cli-path is only available to the setup page");
    }
    if (databricksInternalFeaturesEnabled()) {
      return {
        ...(await omnigentCli.getCliStatus(loadSettings().omnigent_path)),
        customizationDisabled: true,
        accepted: false,
      };
    }
    return applyCliPath(configuredPath);
  });

  // Setup page → native file picker for the omnigent binary. Returns the chosen
  // path (the renderer feeds it back through set-cli-path) or null on cancel.
  ipcMain.handle("omnigent:browse-cli-path", async (event) => {
    if (!isSetupPageSender(event)) {
      throw new Error("browse-cli-path is only available to the setup page");
    }
    if (databricksInternalFeaturesEnabled()) return null;
    const win = BrowserWindow.fromWebContents(event.sender) ?? activeWindow();
    const result = await dialog.showOpenDialog(win ?? undefined, {
      title: "Locate the Omnigent CLI binary",
      properties: ["openFile"],
    });
    if (result.canceled || result.filePaths.length === 0) return null;
    return result.filePaths[0];
  });

  // Setup page → start (or reuse) the local server. Returns its URL so the
  // setup page can hand off to the normal setServerUrl navigation flow.
  ipcMain.handle("omnigent:start-local-server", async (event) => {
    if (!isSetupPageSender(event)) {
      throw new Error("start-local-server is only available to the setup page");
    }
    const cliPath = resolvedCliPath();
    if (!cliPath) {
      const errorMessage = "The omnigent CLI was not found.";
      const errorAction = "Install it or set its path.";
      return { ok: false, error: `${errorMessage} ${errorAction}`, errorMessage, errorAction };
    }
    // Stream the server's startup log lines to the setup page as it boots.
    const onLine = (line) => {
      try {
        event.sender.send("omnigent:local-server-setup-log", { line });
      } catch {
        /* window torn down mid-start */
      }
    };
    return serverManager.startLocalServer(cliPath, onLine);
  });

  // Setup page → install the omnigent CLI (macOS). Runs the bundled
  // install_oss.sh (ensuring uv first) and streams its output to the page, then
  // re-probes status so the caller learns whether the binary is now resolvable.
  // Single-flight guard: a duplicate cli-install (e.g. a renderer effect that
  // re-fired) joins the in-flight install instead of spawning a second one.
  let cliInstallInFlight = null;
  ipcMain.handle("omnigent:cli-install", async (event) => {
    if (!isSetupPageSender(event)) {
      throw new Error("cli-install is only available to the setup page");
    }
    if (cliInstallInFlight) return cliInstallInFlight;
    const onOutput = (text) => {
      try {
        event.sender.send("omnigent:cli-install-log", { line: text });
      } catch {
        /* window torn down mid-install */
      }
    };
    cliInstallInFlight = (async () => {
      const result = await cliInstall.installCli({ onOutput });
      const status = await omnigentCli.getCliStatus(loadSettings().omnigent_path);
      return { ...result, installed: status.installed === true };
    })().finally(() => {
      cliInstallInFlight = null;
    });
    return cliInstallInFlight;
  });

  registerFileReveal({
    ipcMain,
    shell,
    isPinnedOriginSender,
    localHostId: () => omnigentCli.localHostId(),
  });

  registerFolderChooser({
    ipcMain,
    dialog,
    windowFor: (event) => BrowserWindow.fromWebContents(event.sender) ?? undefined,
    isPinnedOriginSender,
  });

  registerTerminalLocalPaths({
    ipcMain,
    isPinnedOriginSender,
    serverUrlForEvent: senderServerUrl,
    // Uncached: the check after the stat must see enrollment that ended during it.
    isHostThisMachine: isHostThisMachineNow,
  });

  // SPA → this machine's identity: is the CLI installed, and its host id. Both
  // come from local config (no `omnigent host status` subprocess), so this is
  // instant — it lets the new-session picker tag/connect "this machine" without
  // waiting on the slow runner-status check.
  ipcMain.handle("omnigent:host-get-identity", (event) => {
    if (!isPinnedOriginSender(event)) {
      console.warn("[omnigent] host-get-identity from untrusted sender dropped");
      return null;
    }
    return {
      cliInstalled: Boolean(hostCliCommand(senderServerUrl(event))),
      hostId: omnigentCli.localHostId(),
    };
  });

  // SPA → the runner picked during onboarding for this window's server, handed
  // over once so the new-session picker can preselect it.
  ipcMain.handle("omnigent:take-onboarding-runner", (event) => {
    if (!isPinnedOriginSender(event)) return null;
    const settings = loadSettings();
    const pending = settings.onboarding_runner;
    if (pending?.origin !== pinnedOrigin(BrowserWindow.fromWebContents(event.sender))) return null;
    delete settings.onboarding_runner;
    saveSettings(settings);
    // A choice the page never took (the user quit onboarding) goes stale.
    if (!(typeof pending.at === "number" && Date.now() - pending.at < ONBOARDING_RUNNER_TTL_MS)) {
      return null;
    }
    return pending.runner === "local" || pending.runner === "remote" ? pending.runner : null;
  });

  // SPA (in-app Settings → Local CLI) → is the CLI installed and runnable,
  // plus the resolved path / version / source. Read-only; pinned-origin gated.
  ipcMain.handle("omnigent:cli-get-status", async (event) => {
    if (!isPinnedOriginSender(event)) {
      console.warn("[omnigent] cli-get-status from untrusted sender dropped");
      return null;
    }
    return {
      ...(await omnigentCli.getCliStatus(loadSettings().omnigent_path)),
      customizationDisabled: databricksInternalFeaturesEnabled(),
    };
  });

  // SPA → reset to auto-detected (clear the override). Chooses no path itself,
  // so it's safe to expose to the SPA. SETTING a path is deliberately NOT
  // exposed here: a connected (remote, semi-trusted) server could otherwise
  // point the CLI at an arbitrary binary that host-control would later spawn
  // (and validation runs `<path> --version`). Choosing a path stays on the
  // bundled file:// setup page.
  ipcMain.handle("omnigent:cli-reset-path", async (event) => {
    if (!isPinnedOriginSender(event)) {
      throw new Error("cli-reset-path is only available to a connected server page");
    }
    if (databricksInternalFeaturesEnabled()) {
      return {
        ...(await omnigentCli.getCliStatus(loadSettings().omnigent_path)),
        customizationDisabled: true,
      };
    }
    return clearCliPath();
  });

  // Updater IPC surface (get/set config, get status, check/download/install).
  // The module owns the handlers and their trusted-sender + consent gates.
  updater.registerIpc();
  aboutWindow.registerIpc();
  customRequestHeadersWindow.registerIpc();
  browserPermissionPrompt.registerIpc();
  updateOverlay.registerIpc();
  returnBanner.registerIpc();
  reconnectOverlay.registerIpc();

  // Mirror the web app's in-app theme onto the native side so the update
  // overlay, native dialogs, and menus track the theme switcher (not just the
  // OS). Value-validated; the worst a page can do is toggle appearance. Still
  // gated to a pinned server page like every other privileged channel, so a
  // foreign page can't drive the shell's native appearance.
  ipcMain.on("omnigent:set-color-scheme", (event, scheme) => {
    if (!isPinnedOriginSender(event)) return;
    if (scheme === "light" || scheme === "dark" || scheme === "system") {
      nativeTheme.themeSource = scheme;
    }
  });

  // Setup page ↔ live color-scheme override (System/Light/Dark) for the wizard.
  // Separate sender gate from the SPA handler above: the setup page isn't a
  // pinned origin. themeSource is process-global and NOT persisted, so it may
  // still hold a value the connected SPA set earlier this run — the wizard must
  // read it on load rather than assume "system".

  // Read the current source + effective appearance so the wizard can seed its
  // radio and `.dark` class on mount (the wizard's dark styles key off the
  // class, not the OS media query). Mirrors update_overlay's initial send.
  ipcMain.handle("omnigent:setup-get-color-scheme", (event) => {
    if (!isSetupPageSender(event)) return null;
    return {
      source: nativeTheme.themeSource,
      effective: nativeTheme.shouldUseDarkColors ? "dark" : "light",
    };
  });

  ipcMain.on("omnigent:setup-set-color-scheme", (event, scheme) => {
    if (!isSetupPageSender(event)) return;
    if (scheme !== "light" && scheme !== "dark" && scheme !== "system") return;
    nativeTheme.themeSource = scheme;
    event.sender.send("omnigent:setup-theme", nativeTheme.shouldUseDarkColors ? "dark" : "light");
  });

  // Track OS appearance changes once, and push to every WebContents CURRENTLY
  // on the setup page — re-checked per send, since setup and the connected SPA
  // share one reused WebContents (a destroyed-only cleanup would leak the push
  // into the SPA after navigation). "System" thus restyles live.
  nativeTheme.on("updated", () => {
    const theme = nativeTheme.shouldUseDarkColors ? "dark" : "light";
    for (const win of BrowserWindow.getAllWindows()) {
      const wc = win.webContents;
      if (wc && !wc.isDestroyed() && isSetupPageUrl(wc.getURL())) {
        wc.send("omnigent:setup-theme", theme);
      }
    }
  });

  // SPA → start / stop / restart this machine's host daemon for the window's
  // own server (the host selection menu's "connect this machine" action).
  ipcMain.handle("omnigent:host-control", async (event, action) => {
    if (!isPinnedOriginSender(event)) {
      throw new Error("host-control is only available to a connected server page");
    }
    const serverUrl = senderServerUrl(event);
    if (!serverUrl) return { ok: false, error: "this window is not connected to a server" };
    const cliCommand = hostCliCommand(serverUrl);
    if (!cliCommand) return { ok: false, error: missingHostCliError(serverUrl) };
    let result;
    if (action === "start" || action === "restart") {
      // Enrolling this machine as a runner executes agent code locally, so it
      // needs explicit user consent that the server's own page can't fake. The
      // isPinnedOriginSender gate above only proves the call came FROM the
      // pinned server's page — not that the USER asked for it — so gate
      // start/restart on a native, main-process confirmation (persisted per
      // origin, so a trusted server is asked just once). stop is fail-safe and
      // stays ungated.
      const win = BrowserWindow.fromWebContents(event.sender);
      if (!(await confirmHostEnrollment(win))) {
        return { ok: false, error: "Hosting wasn't approved for this server." };
      }
      // Ensure the CLI is authenticated for a remote server first (local needs
      // none) — otherwise the host connect would just fail on a 401.
      const auth = await serverManager.ensureServerAuth(cliCommand, serverUrl);
      if (!auth.ok) result = { ok: false, error: auth.error, authError: auth.authError };
      else if (action === "start")
        result = await serverManager.ensureHostConnected(cliCommand, serverUrl);
      else result = await serverManager.restartHost(cliCommand, serverUrl);
    } else if (action === "stop") {
      result = await serverManager.disconnectHost(cliCommand, serverUrl);
    } else {
      result = { ok: false, error: `unknown host action '${action}'` };
    }
    broadcastHostStatus();
    return result;
  });

  // SPA → desktop feature gates. The managed features flag reads true only when
  // the window's own server is managed, never on arbitrary self-hosted servers.
  // Read fresh per call so profile changes apply without a restart.
  const canExtendArca = (event) =>
    databricksInternalFeaturesEnabled() && isDatabricksManagedServerUrl(senderServerUrl(event));

  ipcMain.handle("omnigent:get-desktop-features", (event) => {
    if (!isPinnedOriginSender(event)) {
      console.warn("[omnigent] get-desktop-features from untrusted sender dropped");
      return null;
    }
    const enabled = canExtendArca(event);
    return {
      databricksInternalFeatures: enabled,
      canExtendArca: enabled,
      canRefreshDbcert: enabled,
      arcaPreviewRecovery: true,
      // Importing local Chrome cookies is wired for macOS only (Keychain-decrypted
      // v10 values); the SPA hides the toolbar button everywhere else.
      chromeCookieImport: process.platform === "darwin",
      sshLocalhostPreview: process.platform !== "win32",
      trustedRemoteLocalhostPreview: true,
      // The floating New Agent panel is a macOS panel window.
      floatingComposer: process.platform === "darwin",
      // Settings can read and change the panel's shortcut by id.
      floatingComposerShortcut: process.platform === "darwin",
      // Own paths of items dropped on a terminal on this machine; typed as POSIX shell words.
      ...(process.platform === "win32" ? {} : { terminalLocalPaths: { version: 1 } }),
    };
  });

  // Each connected server manages only its own entries; all grants need shell consent.
  const trustedRemoteHostsResult = (event) => {
    if (!isPinnedOriginSender(event)) {
      return {
        ok: false,
        error: "trusted remote hosts are only available to a connected server page",
      };
    }
    const serverUrl = normalizedServerTarget(senderServerUrl(event));
    if (!serverUrl) return { ok: false, error: "This window is not connected to a server." };
    try {
      return {
        ok: true,
        serverUrl,
        hosts: serializeTrustedRemoteHosts(
          loadSettings({ strict: true }).trusted_remote_hosts,
        ).filter((entry) => entry.server_url === serverUrl),
      };
    } catch {
      return {
        ok: false,
        error: "Could not read desktop settings. Repair settings.json and retry.",
      };
    }
  };
  const requestTrustedRemoteHost = (event, serverUrl, hostId) => {
    const win = BrowserWindow.fromWebContents(event.sender);
    const current = () =>
      win &&
      !win.isDestroyed() &&
      isPinnedOriginSender(event) &&
      normalizedServerTarget(senderServerUrl(event)) === serverUrl;
    return trustedRemoteHostRequests.request(serverUrl, hostId, async () => {
      if (!current()) return null;
      loadSettings({ strict: true });
      const answer = await approveTrustedRemoteHost(win, serverUrl, hostId);
      return current() ? answer : null;
    });
  };
  ipcMain.handle("omnigent:get-trusted-remote-hosts", (event) => trustedRemoteHostsResult(event));
  ipcMain.handle("omnigent:add-trusted-remote-host", async (event, serverUrl, hostId) => {
    const listed = trustedRemoteHostsResult(event);
    if (!listed.ok) return listed;
    const host = normalizeTrustedHostId(hostId);
    if (normalizedServerTarget(serverUrl) !== listed.serverUrl || !host) {
      return { ...listed, ok: false, error: "Enter a host ID for this window's server." };
    }
    const allowed = await requestTrustedRemoteHost(event, listed.serverUrl, host);
    if (!allowed) {
      return {
        ok: false,
        error: trustedRemoteHostRequests.hint(listed.serverUrl, host) ?? "Trust was not saved.",
      };
    }
    return { ...trustedRemoteHostsResult(event), added: true };
  });
  ipcMain.handle("omnigent:remove-trusted-remote-host", (event, serverUrl, hostId) => {
    const listed = trustedRemoteHostsResult(event);
    if (!listed.ok) return listed;
    if (normalizedServerTarget(serverUrl) !== listed.serverUrl) {
      return { ...listed, ok: false, error: "Manage trusted hosts from their server's window." };
    }
    const settings = loadSettings({ strict: true });
    const result = removeTrustedRemoteHost(settings.trusted_remote_hosts, serverUrl, hostId);
    if (!result.removed) {
      return { ...listed, ok: false, error: "That trusted host was not listed." };
    }
    settings.trusted_remote_hosts = result.entries;
    saveSettings(settings);
    return { ...trustedRemoteHostsResult(event), removed: true };
  });

  // SPA → a workspace API call on a session host's local socket. The socket and
  // call shape are checked in workspaceSocket.js; the host checks the token.
  ipcMain.handle("omnigent:workspace-socket-request", (event, request) => {
    if (!isPinnedOriginSender(event)) {
      throw new Error("workspace-socket-request is only available to a connected server page");
    }
    const serverUrl = senderServerUrl(event);
    return workspaceSocketRequest(request, {
      sshDestination: (hostId) => (serverUrl ? sshHosts.destination(serverUrl, hostId) : null),
      verifySshTarget: serverUrl
        ? (hostId, alias, proves) =>
            sshTargetChecks.verify(serverUrl, hostId, alias, {
              approve: () =>
                approveSshTarget(BrowserWindow.fromWebContents(event.sender), serverUrl, alias),
              proves,
            })
        : undefined,
      forwards: workspaceSshForwards,
    });
  });

  // SPA → connect a machine over SSH as a host. Requires the window's pinned origin
  // and revalidates the destination before the shell-owned console asks consent.
  ipcMain.handle("omnigent:ssh-connect", async (event, destination) => {
    if (!isPinnedOriginSender(event)) {
      throw new Error("ssh-connect is only available to a connected server page");
    }
    if (process.platform === "win32") {
      return { ok: false, error: "Connecting over SSH isn't available on Windows yet." };
    }
    const serverUrl = senderServerUrl(event);
    if (!serverUrl) return { ok: false, error: "this window is not connected to a server" };
    // Where Run on Arca is offered, it replaces this path. Re-checked here: the
    // server's own page decides what it shows.
    if (databricksInternalFeaturesEnabled() && isDatabricksManagedServerUrl(serverUrl)) {
      return { ok: false, error: "Connecting over SSH is off here. Use Run on Arca instead." };
    }
    let target;
    try {
      target = sshConnect.validateDestination(destination);
    } catch (error) {
      return { ok: false, error: error.message };
    }
    // On the remote machine, localhost is that machine, so this server is out of
    // its reach; refuse before the install and sign-in rather than after.
    if (isLoopbackServerUrl(serverUrl)) {
      return {
        ok: false,
        error: `${target} can't reach a server on this computer (${new URL(serverUrl).host}). Connect this window to a server ${target} can reach, or, if ${target} runs this server itself, run "omnigent host" there.`,
      };
    }
    const result = await sshConnectFlow.run(
      BrowserWindow.fromWebContents(event.sender),
      serverUrl,
      target,
    );
    // Lets the file viewer read this host's workspace over SSH.
    if (result?.ok && result.identity) {
      try {
        sshHosts.record(serverUrl, result.identity.hostId, target);
      } catch (error) {
        console.warn("[omnigent] couldn't record the SSH host:", error);
      }
    }
    return result;
  });

  // SPA → connect the user's Arca instance to the window's server as a host,
  // by running `isaac omni host --background` on the instance over `arca ssh`.
  // Gated three ways: pinned-origin sender, the managed features flag re-checked
  // HERE (the renderer is not trusted to have checked it), and user consent in
  // the connect console (arca_connect_window.js), which shows the exact command.
  // A connect already in flight is re-surfaced, never refused. The runner
  // enforces CONNECT_TIMEOUT_MS so a wedged command always settles.
  ipcMain.handle("omnigent:arca-connect", async (event) => {
    if (!isPinnedOriginSender(event)) {
      throw new Error("arca-connect is only available to a connected server page");
    }
    if (!databricksInternalFeaturesEnabled()) {
      return { ok: false, error: "Arca support is not enabled on this machine." };
    }
    const serverUrl = senderServerUrl(event);
    if (!serverUrl) return { ok: false, error: "this window is not connected to a server" };
    // Same scope as get-desktop-features, re-checked here: an Arca instance may
    // only be enrolled against a managed server.
    if (!isDatabricksManagedServerUrl(serverUrl)) {
      return { ok: false, error: "Arca hosts can only connect to Databricks-managed servers." };
    }
    const win = BrowserWindow.fromWebContents(event.sender);
    const arcaServerUrl = windowArcaServerUrl(win);
    // It can come from a settings label, so it passes the same gate.
    if (!isDatabricksManagedServerUrl(arcaServerUrl)) {
      return { ok: false, error: "Arca hosts can only connect to Databricks-managed servers." };
    }
    // An auto-connect already running shares its outcome instead of racing a
    // second `arca ssh`.
    const autoRun = arcaAutoConnect.inFlight(arcaServerUrl);
    if (autoRun) {
      const status = await autoRun;
      if (
        status.state === "failed" &&
        status.errorKind === "omni-auth" &&
        isPinnedOriginSender(event) &&
        !win.isDestroyed()
      ) {
        return arcaConnectFlow.run(win, arcaServerUrl);
      }
      return status.state === "online"
        ? { ok: true, alreadyRunning: status.alreadyRunning === true, identity: status.identity }
        : {
            ok: false,
            error: status.error,
            errorKind: status.errorKind,
            authError: status.errorKind === "omni-auth",
          };
    }
    return arcaConnectFlow.run(win, arcaServerUrl);
  });

  let arcaExtendInFlight = false;
  ipcMain.handle("omnigent:arca-extend", async (event, mode) => {
    if (!isPinnedOriginSender(event)) {
      throw new Error("arca-extend is only available to a connected server page");
    }
    if (!canExtendArca(event)) {
      return { ok: false, error: "Arca support is not enabled for this server." };
    }
    if (!arca.ARCA_EXTEND_MODES.includes(mode)) {
      return { ok: false, error: "Unsupported arca extend mode." };
    }
    if (arcaExtendInFlight) return { ok: false, error: "Arca extension is already in progress." };
    arcaExtendInFlight = true;
    try {
      return await arca.runArcaExtend(mode);
    } finally {
      arcaExtendInFlight = false;
    }
  });

  // SPA → renew this machine's dbcert from the expired-dbcert banner. Same
  // gates as arca-extend. Clicks from several windows share one sign-in.
  let dbcertPreflight = null;
  let dbcertGeneration = 0;
  let dbcertRefresh = null;
  ipcMain.handle("omnigent:dbcert-refresh", async (event, options) => {
    if (!isPinnedOriginSender(event)) {
      throw new Error("dbcert-refresh is only available to a connected server page");
    }
    if (!canExtendArca(event)) {
      return { ok: false, error: "dbcert refresh is not enabled for this server." };
    }
    if (!dbcertRefresh) {
      const refresh = {
        renewal: arca.runDbcertRefresh({ skipArcaSync: true }).then((result) => {
          if (result.ok) {
            dbcertGeneration += 1;
            dbcertPreflight = null;
          }
          return result;
        }),
        sync: null,
      };
      refresh.renewal = refresh.renewal.finally(() => {
        if (!refresh.sync && dbcertRefresh === refresh) dbcertRefresh = null;
      });
      dbcertRefresh = refresh;
    }
    const refresh = dbcertRefresh;
    if (options?.skipArcaSync === true) return refresh.renewal;
    refresh.sync ??= refresh.renewal
      .then((result) => (result.ok ? arca.runDbcertArcaSync() : result))
      .finally(() => {
        if (dbcertRefresh === refresh) dbcertRefresh = null;
      });
    return refresh.sync;
  });

  const checkCurrentDbcert = () => {
    if (!dbcertPreflight) {
      const generation = dbcertGeneration;
      const pending = arca
        .checkDbcert()
        .then((result) => (generation === dbcertGeneration ? result : checkCurrentDbcert()))
        .finally(() => {
          if (dbcertPreflight === pending) dbcertPreflight = null;
        });
      dbcertPreflight = pending;
    }
    return dbcertPreflight;
  };
  ipcMain.handle("omnigent:dbcert-check", async (event) => {
    if (!isPinnedOriginSender(event)) {
      throw new Error("dbcert-check is only available to a connected server page");
    }
    if (!canExtendArca(event)) {
      return { ok: false, error: "dbcert checks are not enabled for this server." };
    }
    return checkCurrentDbcert();
  });

  // Push a status ping when a host child connects or exits on its own (no
  // polling) — the server-management module owns the subprocess and reports
  // lifecycle changes here.
  serverManager.onChange(broadcastHostStatus);

  // Embedded browser pane — the `omnigent:browser-*` surface lives in
  // browserIpc.js; the trust gate + per-window registry lookup are injected.
  // Every window's view of each session's browser tabs, and the
  // routing of a tab's calls to the one window with its page
  // (browserTabs.js).
  const windowShowsServer = (win) => {
    const origin = windows.get(win)?.origin;
    return !!origin && originOf(win.webContents.getURL()) === origin;
  };
  const browserTabs = registerBrowserTabsIpc({
    ipcMain,
    isPinnedOriginSender,
    windows: () => windows,
    windowForEvent: (event) => BrowserWindow.fromWebContents(event.sender),
    // A window that navigated to a foreign page keeps its pinned origin.
    showsServer: windowShowsServer,
    // Tabs belong to a server, so two servers on one origin share none.
    serverOf: (state) =>
      (state.serverUrl && normalizeSavedServerUrl(state.serverUrl).replace(/\/+$/, "")) ||
      state.origin,
  });
  // Who an agent's page may reach, and how a refused localhost preview recovers.
  const browserAgentHooks = {
    getAgentContextForEvent: (event, opts) => {
      const win = BrowserWindow.fromWebContents(event.sender);
      const sourceHostId = typeof opts?.sourceHostId === "string" ? opts.sourceHostId : null;
      // Explicit grants follow the resolved server, including sign-in redirects.
      const serverTarget = normalizedServerTarget(senderServerUrl(event));
      // Page supplies the session host ID; main verifies this machine's identity and live enrollment.
      return {
        serverTarget: arcaTarget(windowArcaServerUrl(win)),
        sourceHostId,
        ...(opts?.sessionHostProtocol === SESSION_HOST_PROTOCOL &&
        opts?.trustedRemotePreviewProtocol === TRUSTED_REMOTE_PREVIEW_PROTOCOL &&
        isTrustedRemoteContext(
          readTrustedRemoteHosts(loadSettings().trusted_remote_hosts),
          { serverTarget, sourceHostId },
          serverTarget,
        )
          ? { hostIsTrustedRemotePreview: true, serverTarget }
          : {}),
        ...(opts?.sessionHostProtocol === SESSION_HOST_PROTOCOL &&
        opts?.sshPreviewProtocol === SSH_PREVIEW_PROTOCOL &&
        sshPreviewHosts.allows(windows.get(win)?.serverUrl, sourceHostId)
          ? { hostIsSshPreview: true }
          : {}),
        hostIsThisMachine:
          opts?.sessionHostProtocol === SESSION_HOST_PROTOCOL &&
          isHostThisMachine({
            hostId: sourceHostId,
            serverUrl: windows.get(win)?.serverUrl,
          }),
      };
    },
    recoverAgentNavigationForEvent: async (
      event,
      url,
      sourceHostId,
      rememberedArcaHostId,
      sourceIsArcaHost,
      onRecoveryRequested,
    ) => {
      const context = arcaPreviewRecoveryContextForEvent(
        event,
        url,
        sourceHostId,
        rememberedArcaHostId,
        sourceIsArcaHost,
      );
      if (!context) return false;
      onRecoveryRequested?.();
      const { target } = context;
      if (pendingPreviewReconnects.has(target)) return false;
      const declinedUntil = arcaPreviewDeclinedUntil.get(target) ?? 0;
      if (declinedUntil > Date.now()) return false;
      arcaPreviewDeclinedUntil.delete(target);
      try {
        if ((await refreshArcaBinary({ previewRecoveryRequested: true })) === null) return false;
        if (context.win.isDestroyed()) return false;
        if (!arcaAutoConnectFeatureEnabled() || !context.rememberedMatchesSource) {
          startArcaPreviewConsentRecovery(context);
          return false;
        }
        const current = arcaAutoConnect.getStatus(target);
        const status =
          current.state === "failed"
            ? await arcaAutoConnect.retry(target)
            : await arcaAutoConnect.ensure(target);
        return status.state === "online" && arcaIdentities.get(target)?.hostId === sourceHostId;
      } catch (error) {
        console.warn(`[omnigent] Arca preview recovery failed: ${String(error)}`);
        return false;
      }
    },
    requestPreviewHostForEvent: async (event, url, opts) => {
      const win = BrowserWindow.fromWebContents(event.sender);
      const serverUrl = senderServerUrl(event);
      const sourceHostId = opts?.sourceHostId;
      if (
        !win ||
        opts?.sessionHostProtocol !== SESSION_HOST_PROTOCOL ||
        opts?.sshPreviewProtocol !== SSH_PREVIEW_PROTOCOL ||
        process.platform === "win32" ||
        win.isDestroyed() ||
        !isPinnedOriginSender(event) ||
        !isLoopbackPreviewUrl(url) ||
        pendingPreviewReconnects.has(previewRecoveryTargetForEvent(event, url)?.target) ||
        sshPreviewHosts.allows(serverUrl, sourceHostId)
      ) {
        return false;
      }
      return sshPreviewHosts.request(
        serverUrl,
        sourceHostId,
        (destination, needsVerification) =>
          approveSshPreviewHost(win, serverUrl, destination, needsVerification),
        opts?.sourceSshTarget,
      );
    },
    requestTrustedRemoteHostForEvent: async (event, url, opts) => {
      const win = BrowserWindow.fromWebContents(event.sender);
      const sourceHostId = normalizeTrustedHostId(opts?.sourceHostId);
      if (
        !win ||
        opts?.sessionHostProtocol !== SESSION_HOST_PROTOCOL ||
        opts?.trustedRemotePreviewProtocol !== TRUSTED_REMOTE_PREVIEW_PROTOCOL ||
        win.isDestroyed() ||
        !isPinnedOriginSender(event) ||
        !isLoopbackPreviewUrl(url)
      ) {
        return false;
      }
      const serverUrl = normalizedServerTarget(senderServerUrl(event));
      if (!serverUrl) return false;
      // A declined or failed SSH check must not lead to another permission question.
      if (sshPreviewHosts.hint(senderServerUrl(event), opts?.sourceHostId)) return false;
      return requestTrustedRemoteHost(event, serverUrl, sourceHostId);
    },
    getAgentNavigationHintForEvent: (
      event,
      url,
      sourceHostId,
      rememberedArcaHostId,
      sourceIsArcaHost,
      localhostBlocked = false,
      trustedRemotePreviewProtocol,
    ) => {
      const previewHint = isLoopbackPreviewUrl(url)
        ? sshPreviewHosts.hint(senderServerUrl(event), sourceHostId)
        : null;
      if (previewHint) return previewHint;
      const targetContext = previewRecoveryTargetForEvent(event, url);
      if (!targetContext) {
        if (!localhostBlocked || !isLoopbackPreviewUrl(url) || !sourceHostId) return null;
        if (trustedRemotePreviewProtocol !== TRUSTED_REMOTE_PREVIEW_PROTOCOL) {
          return "This server's web app does not support settings-based localhost previews. Update it, then retry.";
        }
        const serverUrl = normalizedServerTarget(senderServerUrl(event));
        if (!serverUrl) return null;
        const declinedHint = trustedRemoteHostRequests.hint(serverUrl, sourceHostId);
        if (declinedHint) return declinedHint;
        const entry = JSON.stringify({ server_url: serverUrl, host_id: sourceHostId });
        return `To allow localhost previews from this session's host, trust it in Settings, or add ${entry} to trusted_remote_hosts in the desktop settings.json, then retry the preview.`;
      }
      if (typeof rememberedArcaHostId !== "string") {
        return "Open New session > Host > Run on Arca to restore its connection details, then retry the preview.";
      }
      const context = arcaPreviewRecoveryContextForEvent(
        event,
        url,
        sourceHostId,
        rememberedArcaHostId,
        sourceIsArcaHost,
      );
      if (!context) {
        return "This session's host can't be verified as Arca, so its localhost preview remains unavailable.";
      }
      const { target } = context;
      if ((arcaPreviewDeclinedUntil.get(target) ?? 0) > Date.now()) {
        return "Reconnect was declined. Wait a moment, then retry the preview to show the prompt again.";
      }
      if (pendingPreviewReconnects.has(target)) {
        return "Finish the Arca reconnect in Omnigent, then retry the preview.";
      }
      return "Omnigent couldn't restore the Arca connection details. Retry the preview to reconnect.";
    },
  };
  if (process.platform === "darwin") {
    const macChromeLog = (message) => console.log(`[omnigent] ${message}`);
    macChromeHost = createMacChromeHost({
      userDataPath: app.getPath("userData"),
      showConsentDialog: macChromeConsentDialog(dialog, { app }),
      isServerSender: isPinnedOriginSender,
      log: macChromeLog,
    });
    registerMacChromeAgentIpc(macChromeHost, {
      ipcMain,
      BrowserWindow,
      // Electron's own Chromium resolver and proxy settings: the same Mac network and system
      // proxy as Mac Chrome uses, though not Chrome's own resolver or its cache.
      resolveHost: async (hostname) => {
        const { endpoints } = await session.defaultSession.resolveHost(hostname);
        return endpoints.map((endpoint) => endpoint.address);
      },
      resolveProxy: (url) => session.defaultSession.resolveProxy(url),
      log: macChromeLog,
    });
    registerMacChromeViewerIpc(macChromeHost, {
      ipcMain,
      MessageChannelMain,
      dialog,
      BrowserWindow,
      log: macChromeLog,
      openExternal: (url) => shell.openExternal(url),
    });
  }
  registerBrowserIpc({
    ipcMain,
    isPinnedOriginSender,
    getRegistryForEvent: browserRegistryForSender,
    getWindowForEvent: (event) => BrowserWindow.fromWebContents(event.sender),
    showsServerForEvent: (event) => {
      const win = BrowserWindow.fromWebContents(event.sender);
      return !!win && windowShowsServer(win);
    },
    routeViewForEvent: browserTabs.route, // a tab's one page, in its window
    whileOpeningView: browserTabs.whileOpening,
    refuseCloseForEvent: browserTabs.refuseClose,
    ...browserAgentHooks,
  });
}

// ---------------------------------------------------------------------------
// Deep links (`omnigent://<hostname>/c/<session_id>`)
//
// An OS-clicked `omnigent://` URL opens the named session on the named server.
// The decision logic (parse + window selection) is PURE in src/deepLink.js and
// unit-tested there; this section owns ingestion, the queue, and the
// orchestrator. See README "Deep links".
//
// Ingestion: macOS fires `open-url` (which can precede app.whenReady),
// Windows/Linux funnel a second launch through `second-instance` (argv), and a
// cold-start first instance also carries the URL in process.argv. All three
// push onto one queue drained SERIALIZED (one link at a time) so two links
// can't race two consent dialogs or two windows onto the same origin.
// ---------------------------------------------------------------------------

/**
 * Full server URL (origin, or origin+mount) of a server the user previously
 * connected to, whose origin matches `origin`; null when none. Reusing the
 * recorded URL means a deep link to a KNOWN workspace server opens WITHOUT the
 * network probe — the mount is already in the saved URL. Used both to detect
 * "known" (for the consent gate) and to skip probe-based expansion.
 *
 * @param {string} origin e.g. ``"https://my-workspace.cloud.databricks.com"``.
 * @returns {string | null}
 */
function findKnownServerUrl(origin) {
  const settings = loadSettings();
  /** @type {string[]} */
  const candidates = [];
  if (typeof settings.server_url === "string") candidates.push(settings.server_url);
  if (Array.isArray(settings.recent_servers)) {
    for (const u of settings.recent_servers) if (typeof u === "string") candidates.push(u);
  }
  for (const u of candidates) {
    if (originOf(u) === origin) return u;
  }
  return null;
}

/**
 * Origins of every server the user previously connected to (saved default +
 * recent servers). The set used to tell a known server (open without consent)
 * from a never-connected one (ask consent — pinning is a privilege grant).
 *
 * @returns {string[]}
 */
function knownOrigins() {
  const settings = loadSettings();
  /** @type {Set<string>} */
  const origins = new Set();
  if (typeof settings.server_url === "string") {
    const o = originOf(settings.server_url);
    if (o) origins.add(o);
  }
  if (Array.isArray(settings.recent_servers)) {
    for (const u of settings.recent_servers) {
      if (typeof u === "string") {
        const o = originOf(u);
        if (o) origins.add(o);
      }
    }
  }
  return [...origins];
}

/**
 * Record a server URL at the head of the persisted recent-servers list (a
 * user who just consented to a deep link to a new server should not have to
 * consent again next time). Does NOT overwrite the saved default server — a
 * clicked link never changes which server you land on at launch.
 *
 * @param {string} serverUrl
 */
function rememberServerUrl(serverUrl) {
  const settings = loadSettings();
  rememberRecentServer(settings, serverUrl);
  saveSettings(settings);
}

/**
 * Restore (if minimized) and bring a window in front of other apps. No-op when
 * absent/destroyed.
 *
 * @param {BrowserWindow | null | undefined} win
 */
function focusAndRestore(win) {
  if (!win || win.isDestroyed()) return;
  if (win.isMinimized()) win.restore();
  win.show();
  win.focus();
  // A request from a browser page doesn't activate the app the way an OS link does.
  if (process.platform === "darwin") app.focus({ steal: true });
}

/**
 * The focused connected window, when its SPA reported it can run `command`.
 *
 * @param {string} command
 * @returns {BrowserWindow | null}
 */
function desktopCommandTarget(command) {
  const target = focusedConnectedWindow(BrowserWindow.getFocusedWindow(), windows);
  return target && windows.get(target)?.desktopCommands?.commands.has(command) ? target : null;
}

/**
 * The window to ask in before quitting: the focused one, else any other whose
 * SPA can ask.
 *
 * @returns {BrowserWindow | null}
 */
function quitPromptWindow() {
  // A hung page can't show the dialog or answer it, so it doesn't count.
  return (
    [BrowserWindow.getFocusedWindow(), ...windows.keys()].find(
      (win) =>
        focusedConnectedWindow(win, windows) &&
        !windows.get(win).unresponsive &&
        windows.get(win).desktopCommands?.commands.has("quit"),
    ) ?? null
  );
}

/**
 * Hand a native menu command to a window's SPA (see desktopCommands.js).
 *
 * @param {BrowserWindow | null} win
 * @param {string} command
 * @param {{ browserViewId?: string | null, closingQuits?: boolean, quitDetail?: string | null }} [extra]
 */
function sendDesktopCommand(win, command, extra = {}) {
  if (!win || win.isDestroyed()) return;
  try {
    win.webContents.send("omnigent:desktop-command", { command, ...extra });
  } catch {
    // Window torn down between the check and the send; ignore.
  }
}

/**
 * The embedded browser view (by view ID) holding keyboard focus in `win`, or
 * null. Only the attached view (or its design tool's overlay) can hold focus.
 *
 * @param {BrowserWindow} win
 * @returns {string | null}
 */
function focusedBrowserViewId(win) {
  const registry = windows.get(win)?.browserRegistry;
  const viewId = registry?.activeConversationId() ?? null;
  if (viewId === null) return null;
  try {
    return isBrowserViewFocused(registry.get(viewId)) ? viewId : null;
  } catch {
    return null;
  }
}

/**
 * Close (⌘W / Ctrl+W). A connected SPA closes whatever has focus: a workspace
 * tab, the open session, or the window itself after a confirmation. Shell-owned
 * windows (About, the find bar) and pages without that support close the window.
 */
function closeFocused() {
  const focused = BrowserWindow.getFocusedWindow();
  if (!focused || focused.isDestroyed()) return;
  const target = desktopCommandTarget("close");
  if (target && !windows.get(target)?.unresponsive) {
    sendDesktopCommand(target, "close", {
      browserViewId: focusedBrowserViewId(target),
      // Off macOS, closing the last window quits; the page's confirmation says so.
      closingQuits:
        process.platform !== "darwin" && isMainWindow(target) && mainWindows().length === 1,
    });
    return;
  }
  focused.close();
}

/**
 * Back/Forward. A focused embedded web page steps its own history, as in a
 * browser; otherwise the page steps in-app history.
 *
 * @param {BrowserWindow | null} win
 * @param {"go-back" | "go-forward"} command
 */
function goInHistory(win, command) {
  if (!win || !windows.get(win)?.desktopCommands?.commands.has(command)) return;
  const viewId = focusedBrowserViewId(win);
  const view = viewId ? windows.get(win).browserRegistry.get(viewId)?.view : null;
  if (view) {
    (command === "go-back" ? goBack : goForward)(view.webContents);
    return;
  }
  sendDesktopCommand(win, command);
}

/**
 * Reload (⌘R). A focused embedded web page reloads itself instead of the app
 * around it; otherwise the page decides (its browser toolbar, else the app).
 */
function reloadFocused() {
  const focused = BrowserWindow.getFocusedWindow();
  if (!focused || focused.isDestroyed()) return;
  const target = desktopCommandTarget("reload");
  const viewId = target ? focusedBrowserViewId(target) : null;
  const view = viewId ? windows.get(target).browserRegistry.get(viewId)?.view : null;
  if (view) view.webContents.reload();
  // A hung page can't run its own reload, so its window reloads directly.
  else if (target && !windows.get(target).unresponsive) sendDesktopCommand(target, "reload");
  else (target ?? focused).webContents.reload();
}

/**
 * Take keyboard focus back from an embedded page, then hand `command` to the
 * app, naming the page that had focus so the app can return to it.
 */
function focusAppAndSend(command) {
  const target = desktopCommandTarget(command);
  if (!target) return;
  const browserViewId = focusedBrowserViewId(target);
  target.webContents.focus();
  sendDesktopCommand(target, command, { browserViewId });
}

/**
 * Tell a pinned window's SPA to navigate in-place to a basename-less app path
 * (`/c/<id>`, `/settings`), without a reload. The embedded build's
 * `basenamedRouting` rebases it under the mount. Main→renderer only; the page
 * cannot invoke it. Callers send only while the pinned app is visible.
 *
 * @param {BrowserWindow | null | undefined} win
 * @param {string} routePath
 */
function sendOpenPath(win, routePath) {
  if (!win || win.isDestroyed()) return;
  console.log(`[omnigent] send open-path ${routePath}`);
  try {
    win.webContents.send("omnigent:open-path", routePath);
  } catch {
    // Window torn down between the check and the send; ignore.
  }
}

/**
 * Native, main-process confirmation before opening a deep link to a server
 * the user has NEVER connected to — because pinning a new origin is a
 * privilege grant (notifications, badge, mic), and a clicked link must not
 * silently pin an attacker-chosen origin. Mirrors confirmHostEnrollment /
 * confirmExternalProtocol: Cancel is the safe default, the full origin is
 * shown so the user can see exactly what they'd connect to. The conversation
 * id is NOT shown (it's an opaque server-owned identifier; the server is the
 * trust decision, not the path).
 *
 * @param {BrowserWindow} parent The window to parent the dialog on.
 * @param {string} targetOrigin The server origin to connect to.
 * @returns {Promise<boolean>} True when the user chose Open.
 */
async function confirmOpenDeepLink(parent, targetOrigin) {
  let host = targetOrigin;
  try {
    host = new URL(targetOrigin).host || targetOrigin;
  } catch {
    // Keep the full origin string if it somehow doesn't parse.
  }
  const icon = nativeImage.createFromPath(ICON_PNG);
  const { response } = await dialog.showMessageBox(parent, {
    type: "warning",
    icon: icon.isEmpty() ? undefined : icon,
    title: "Omnigent",
    message: `Open this Omnigent link?`,
    detail:
      `This link will connect Omnigent to ${host}.\n\n` +
      `Only open links from a server you trust — once connected, it can show ` +
      `notifications and (when you allow it) manage this machine as a runner.`,
    buttons: ["Cancel", "Open"],
    defaultId: 0, // Cancel is the safe default
    cancelId: 0,
    noLink: true,
  });
  return response === 1;
}

/**
 * The loopback listener a server's web page uses to hand a conversation to this
 * app (see README "Opening a conversation from the browser"); null until ready,
 * and when every port is taken.
 *
 * @type {{ port: number, close: () => Promise<void> } | null}
 */
let desktopOpenServer = null;

/** How long a browser's hand-off waits for a window to show the conversation, and how often it looks. */
let browserHandoffTimeoutMs = 8000;
const BROWSER_HANDOFF_POLL_MS = 100;

/**
 * Forget the conversation a window's page reported once that page is gone: a
 * new document, or a crashed one, hasn't shown anything yet.
 *
 * @param {BrowserWindow} win
 */
function registerConversationShownReset(win) {
  const forget = () => {
    const state = windows.get(win);
    if (state) state.shownConversationId = null;
  };
  win.webContents.on("did-navigate", forget);
  win.webContents.on("render-process-gone", forget);
}

/**
 * Whether a main window on this deep link's server reported that its page has
 * loaded the conversation. The address alone doesn't say so: a signed-out page
 * sits on the conversation's address before it goes to sign-in. A page too old
 * to report never counts.
 *
 * @param {{ origin: string, path: string }} target A parsed deep link.
 * @returns {boolean}
 */
function showsConversation(target) {
  const conversationId = /^\/c\/([^/?]+)/.exec(target.path)?.[1];
  if (!conversationId) return false;
  return mainWindows().some(
    (win) =>
      pinnedOrigin(win) === target.origin &&
      serverPageShown(win) === "app" &&
      windows.get(win)?.shownConversationId === conversationId,
  );
}

/**
 * Open a conversation a browser page handed over, and report whether a window
 * ended up showing it, so the page stays put when the app could not.
 *
 * @param {string} link e.g. ``"omnigent://localhost:8000/c/conv_abc"``.
 * @returns {Promise<boolean>}
 */
async function openConversationFromBrowser(link) {
  const target = parseOmnigentDeepLink(link);
  if (!target) return false;
  enqueueDeepLink(link);
  const deadline = Date.now() + browserHandoffTimeoutMs;
  while (!showsConversation(target)) {
    if (Date.now() >= deadline) return false;
    // oxlint-disable-next-line no-await-in-loop -- polling until the window has navigated
    await new Promise((resolve) => {
      setTimeout(resolve, BROWSER_HANDOFF_POLL_MS);
    });
  }
  return true;
}

/**
 * Listen for conversations handed over by the web page of a server the user
 * has connected this app to. Other origins are refused, so a page can never
 * make the app connect to a new server or show a prompt.
 */
async function startDesktopOpenListener() {
  const isConnected = (origin) => knownOrigins().includes(origin) || isPinnedServerUrl(origin);
  const { identityOf } = createDatabricksHostIdentities({
    isDatabricksHost: isDatabricksOAuthServerUrl,
  });
  // A Databricks account's shared host serves pages for workspaces the app reaches on their own hosts.
  const workspacesBehind = (origin) => {
    const pinned = [...windows.values()].map((state) => state.origin).filter(Boolean);
    return connectedWorkspacesBehind(
      origin,
      [...new Set([...knownOrigins(), ...pinned])],
      identityOf,
    );
  };
  // Asked ahead, so the first page to look for the app isn't kept waiting on these hosts.
  for (const origin of knownOrigins()) void identityOf(origin);
  desktopOpenServer = await startDesktopOpenServer({
    isKnownOrigin: (origin) =>
      isConnected(origin) || workspacesBehind(origin).then((behind) => behind.length > 0),
    serverOriginFor: async (origin, pageUrl) => {
      if (isConnected(origin)) return origin;
      const workspaceId = pageWorkspaceId(origin, pageUrl);
      const workspaces = workspaceId === null ? [] : await workspacesBehind(origin);
      return workspaces.find((workspace) => workspace.workspaceId === workspaceId)?.origin ?? null;
    },
    openLink: openConversationFromBrowser,
  });
  console.log(
    desktopOpenServer
      ? `[omnigent] desktop-open: listening on 127.0.0.1:${desktopOpenServer.port}`
      : "[omnigent] desktop-open: no free port; pages can't hand conversations to this app",
  );
}

/** Deep links awaiting handling, in arrival order. */
const pendingDeepLinks = [];
/** True while a deep link is being handled — the drain runs one at a time. */
let deepLinkInFlight = false;

/**
 * Queue a deep link for handling. Unrecognized links (parseOmnigentDeepLink
 * null) are dropped here so they never reach the queue. Draining is a no-op
 * before app.whenReady (see drainPendingDeepLinks) — `open-url` can fire
 * pre-ready on macOS, and the cold-start argv scan runs at lock time.
 *
 * @param {string} raw
 */
function enqueueDeepLink(raw) {
  if (!parseOmnigentDeepLink(raw)) {
    console.log("[omnigent] deep-link: ignored unrecognized URL");
    return;
  }
  console.log(`[omnigent] deep-link: queued (ready=${app.isReady()})`);
  pendingDeepLinks.push(raw);
  drainPendingDeepLinks();
}

/**
 * Handle queued deep links one at a time. No-ops before app.isReady() (the
 * whenReady block drains once setup is done). After a link is handled, if no
 * window ended up open (e.g. consent was cancelled at cold start) it opens the
 * default launch window so the app is never left windowless.
 */
function drainPendingDeepLinks() {
  if (!app.isReady()) return; // queue until ready; whenReady drains
  if (deepLinkInFlight) return;
  const next = pendingDeepLinks.shift();
  if (next === undefined) return;
  deepLinkInFlight = true;
  void handleDeepLink(next)
    .catch((err) => console.warn("[omnigent] deep-link handling failed:", err))
    .finally(() => {
      deepLinkInFlight = false;
      if (pendingDeepLinks.length > 0) {
        drainPendingDeepLinks();
      } else if (mainWindows().length === 0) {
        // A cancelled consent at cold start left no main window — open the default.
        createWindow();
      }
    });
}

/**
 * Open an `omnigent://` deep link on the right window. The window-selection
 * decision (reuse an existing window on that server in-place vs. reload it vs.
 * open a new one vs. ask consent for an unknown server) is made by the PURE
 * chooseDeepLinkStrategy(); this orchestrator snapshots the live windows and
 * executes the decision. Serialized by drainPendingDeepLinks.
 *
 * No pre-consent network request. The decision runs on `parsed.origin`, which
 * the link itself fixes (no fetch). A KNOWN server's recorded URL (already
 * mount-bearing) is reused as-is. The workspace mount probe
 * (expandDatabricksWorkspaceUrl) runs ONLY after the user consents to an
 * UNKNOWN server — so clicking (or the OS dispatching) a link to an
 * attacker-chosen host makes no HTTP request until the user has agreed. The
 * probe is safe post-consent because it can only append a path (`/omnigent`)
 * under the SAME origin — it never changes the origin the user approved.
 *
 * @param {string} raw The raw `omnigent://...` URL.
 * @returns {Promise<void>}
 */
async function handleDeepLink(raw) {
  const parsed = parseOmnigentDeepLink(raw);
  if (!parsed || !(await acceptCliDeepLink(raw))) return;

  // The origin is fixed by the link itself — no network request needed for the
  // decision. expandDatabricksWorkspaceUrl only appends a mount path under this
  // same origin, so approving the origin is approving the server.
  const targetOrigin = parsed.origin;
  // A KNOWN server: reuse its recorded URL (already mount-bearing, e.g.
  // `https://host/omnigent`) so we SKIP the probe entirely. null for an
  // unknown server — the mount is discovered AFTER consent (see consent-unknown).
  const known = findKnownServerUrl(targetOrigin);

  // Snapshot the live windows (creation order) for the pure decision.
  const winList = mainWindows();
  const focused = BrowserWindow.getFocusedWindow();
  const focusedIndex = isMainWindow(focused) ? winList.indexOf(focused) : -1;
  const decision = chooseDeepLinkStrategy({
    targetOrigin,
    windows: winList.map((win) => ({
      origin: windows.get(win).origin,
      currentOrigin: win.isDestroyed() ? null : originOf(win.webContents.getURL()),
    })),
    knownOrigins: knownOrigins(),
    focusedIndex: focusedIndex < 0 ? null : focusedIndex,
  });
  console.log(
    `[omnigent] deep-link: strategy=${decision.strategy} ` +
      `target=${targetOrigin} known=${known ? "yes" : "no"} ` +
      `windows=${winList.length}`,
  );

  switch (decision.strategy) {
    case "reuse-inplace": {
      const win = winList[decision.windowIndex];
      focusAndRestore(win);
      sendOpenPath(win, parsed.path);
      return;
    }
    case "reuse-reload": {
      const win = winList[decision.windowIndex];
      // Reload against THIS window's own recorded server URL (authoritative for
      // it, and correct for ephemeral windows whose origin isn't in settings —
      // `known` would be null there). A pinned window always has a serverUrl.
      const winServerUrl = windows.get(win).serverUrl;
      focusAndRestore(win);
      await loadServerUrl(win, winServerUrl, parsed.path).catch(() => {});
      return;
    }
    case "open-known": {
      const win = createWindow(undefined, { serverUrl: known, path: parsed.path });
      focusAndRestore(win);
      return;
    }
    case "consent-unknown": {
      // Cold start to an unknown server may have no window to parent the dialog
      // on — create the launch window first so the dialog has a parent and the
      // app is never stranded windowless (it becomes the deep-link window on
      // consent, or stays as the normal launch window on cancel).
      let parent = activeWindow();
      if (!parent) parent = createWindow();
      if (!(await confirmOpenDeepLink(parent, targetOrigin))) return; // cancelled
      // Consent given — NOW probe to discover the workspace mount. The origin
      // is unchanged (the probe only appends a path under it), so the consent
      // decision stands; the user approved connecting to this host.
      const serverUrl = await expandDatabricksWorkspaceUrl(targetOrigin);
      if (!originOf(serverUrl)) return; // expansion yielded an unparseable URL
      // Reuse the just-created setup-page window instead of opening a second;
      // if a window was already open (warm start), open a new one.
      if (!pinnedOrigin(parent)) {
        await loadServerUrl(parent, serverUrl, parsed.path).catch(() => {});
        focusAndRestore(parent);
      } else {
        const win = createWindow(undefined, { serverUrl, path: parsed.path });
        focusAndRestore(win);
      }
      // Record the newly-trusted server so the next link is frictionless.
      rememberServerUrl(serverUrl);
      return;
    }
  }
}

// ---------------------------------------------------------------------------
// App lifecycle
// ---------------------------------------------------------------------------

// Name drives the macOS app menu title and the notification source name.
app.setName(isDevBuild ? "Omnigent Dev" : "Omnigent");
const previewProfile =
  isDevBuild && nativeBrowserTabs && app.commandLine.getSwitchValue("user-data-dir");
const isolatedPreview = !!previewProfile && path.isAbsolute(previewProfile);
if (isDevBuild) {
  const devData = isolatedPreview
    ? previewProfile
    : path.join(app.getPath("appData"), "Omnigent Dev");
  fs.mkdirSync(devData, { recursive: true });
  app.setPath("userData", devData);
}

// Single-instance: focus the existing window instead of opening a second.
const gotLock = app.requestSingleInstanceLock();
if (!gotLock) {
  app.quit();
} else {
  // Cold-start argv scan. Windows/Linux: the OS launches the app with the
  // omnigent:// URL as a command-line arg. macOS packaged builds get URLs via
  // `open-url` (Apple Events), never argv — but in DEV the generic Electron.app
  // bundle that `setAsDefaultProtocolClient` registers can't be reliably
  // targeted by `open` (it launches a fresh Electron window instead of the
  // running `electron .` instance), so we scan argv on ALL platforms to let
  // `npm start -- 'omnigent://...'` exercise the real code path on macOS too.
  // Safe: a packaged macOS launch has no omnigent:// in argv, so no double-handling.
  for (const arg of process.argv) {
    if (typeof arg === "string" && arg.startsWith("omnigent://")) enqueueDeepLink(arg);
  }

  // macOS: `open-url` fires for omnigent:// links, including BEFORE
  // app.whenReady (cold start). preventDefault stops the OS from also handing
  // the URL to the default browser; enqueueDeepLink queues it and
  // drainPendingDeepLinks no-ops until ready, so the pre-ready race can't
  // touch windows that don't exist yet.
  app.on("open-url", (event, url) => {
    event.preventDefault();
    enqueueDeepLink(url);
  });

  app.on("second-instance", (_event, argv) => {
    // Deep-link warm start: the OS launched a second instance with the
    // omnigent:// URL on its command line; the single-instance lock funnels
    // it here. On Windows/Linux that's the OS dispatch; on macOS it's how a
    // second `npm start -- 'omnigent://...'` reaches the running DEV instance
    // (since `open` can't target the dev binary — see the cold-start argv
    // scan above). A plain second launch (no URL) just focuses an existing window.
    let handledUrl = false;
    for (const arg of argv) {
      if (typeof arg === "string" && arg.startsWith("omnigent://")) {
        enqueueDeepLink(arg);
        handledUrl = true;
      }
    }
    if (!handledUrl) {
      const win = activeWindow();
      if (win) {
        if (win.isMinimized()) win.restore();
        win.focus();
      }
    }
  });

  app.whenReady().then(() => {
    diagnostics.initialize(app);
    // App User Model ID so Windows attributes notifications/taskbar correctly.
    if (process.platform === "win32")
      app.setAppUserModelId(isDevBuild ? DEV_DOMAIN : "ai.omnigent.desktop");
    applyDockIcon();
    registerPermissions();
    registerLocalhostAccess();
    registerSessionExpiryAccess();
    registerIpc();
    buildMenu();
    globalShowShortcut.apply();
    // Patch PATH for GUI-launched Electron on macOS/Linux:
    // A desktop launcher inherits a minimal system PATH that omits directories like
    // /opt/homebrew/bin and ~/.nvm/... where CLI tools (claude, codex, tmux) live.
    // One synchronous interactive+login shell invocation at startup (`$SHELL -ilc`)
    // resolves the user's full PATH; we merge it into process.env so every
    // subsequent spawn/execFile call inherits it. Runs before resolvedCliPath()
    // (a PATH consumer) and any host spawn, so the ordering guarantee is implicit.
    const { resolveLoginShellPath, mergePath } = require("./loginShellPath");
    const loginPath = resolveLoginShellPath();
    if (loginPath) {
      process.env.PATH = mergePath(process.env.PATH, loginPath);
    }
    // Resolve the CLI path once at startup so the first status/control call is
    // instant (primes the in-memory cache in resolvedCliPath); also lets the
    // setup page / Local CLI settings pre-fill the resolved path immediately.
    resolvedCliPath();
    // Register the omnigent:// scheme so OS clicks route to this app. The
    // build manifest (package.json `build.protocols`) is the reliable
    // per-install registration that survives reinstalls; this lets dev
    // (`electron .`) clicks route to the running dev instance too. No-op
    // (returns false) when another app is already the default handler.
    if (!isolatedPreview) {
      app.setAsDefaultProtocolClient("omnigent");
      void startDesktopOpenListener();
    }
    // If a deep link arrived before ready (macOS open-url, or Windows/Linux
    // argv), open it instead of the default launch window; the drain's
    // fallback opens a default window if a consent is cancelled. Otherwise
    // open the saved server (or setup page) as before.
    if (pendingDeepLinks.length > 0) {
      drainPendingDeepLinks();
    } else {
      createWindow();
    }
    if (nativeBrowserPreview) openNativeBrowserWindow({ BrowserWindow, dialog });
    updater.init();
    // The menu reflects the focused window: Sign Out of Server, and the
    // commands (and Pin/Archive labels) its SPA reported.
    app.on("browser-window-focus", (_event, focused) => {
      if (isMainWindow(focused)) {
        mainWindowFocusOrder = [
          focused,
          ...mainWindowFocusOrder.filter((win) => win !== focused && !win.isDestroyed()),
        ];
        // Clicking an Omnigent window hides the floating panel, keeping its draft.
        floatingComposerController?.mainWindowFocused();
      }
      buildMenu();
    });

    app.on("activate", () => {
      // macOS: re-create the window when the dock icon is clicked and none
      // open. Skip while a deep link is being handled (or queued) — it opens
      // its own window, and racing a default window here would double-open at
      // cold start (whenReady skipped its own createWindow for the pending link).
      if (mainWindows().length === 0 && !deepLinkInFlight && pendingDeepLinks.length === 0) {
        createWindow();
      }
    });
  });

  app.on("will-quit", () => {
    globalShortcut.unregisterAll();
    void desktopOpenServer?.close();
    workspaceSshForwards.closeAll();
  });
  app.on("window-all-closed", () => {
    // macOS apps typically stay alive until Cmd-Q.
    if (process.platform !== "darwin") app.quit();
  });

  // Tear down what this app started: SIGTERM any host children it spawned and
  // stop a local server it owns. The desktop owns its host connections (the
  // confirmed lifecycle), so quitting disconnects this machine. We defer the
  // quit until cleanup finishes, then re-issue it.
  //
  // Hard safety cap: the only thing that ever lets the quit proceed is the
  // re-issued app.quit() in .finally — and re-issuing app.quit() after
  // before-quit's preventDefault() is a known intermittently-unreliable
  // Electron behavior (electron/electron#4994, #33643, #39094). If that re-issue
  // is a no-op, or shutdown hangs (a stuck `omnigent server stop`), the app
  // would otherwise stay up with its window still open — looking exactly like
  // "refuses to quit". So if graceful cleanup + the re-issued quit haven't
  // terminated the process within quitCleanupTimeoutMs, force-exit. Host
  // children are SIGKILL'd at 4s and a normal `omnigent server stop` is sub-
  // second, so a normal quit completes well under the cap; the cap only trips
  // when something is genuinely stuck, and force-exiting then is strictly
  // better than a hung app. A cut-off server stop only leaves a daemon with a
  // pidfile that the next launch reuses or `omnigent server stop` reclaims.
  let quitCleanupDone = false;
  let quitCleanupStarted = false;
  let quitForceExitTimer = null;
  const clearQuitForceExitTimer = () => {
    if (quitForceExitTimer === null) return;
    clearTimeout(quitForceExitTimer);
    quitForceExitTimer = null;
  };
  app.on("quit", clearQuitForceExitTimer);
  app.on("before-quit", (event) => {
    appQuitting = true;
    quitConfirmation.quitStarted();
    // Forced exits below skip will-quit, so SSH connections are torn down here first.
    workspaceSshForwards.closeAll();
    if (quitCleanupDone) return;
    // A second quit (e.g. Cmd-Q again during the SIGKILL grace window) must not
    // re-enter shutdown() concurrently — just keep deferring until the first
    // cleanup finishes and re-issues the quit.
    event.preventDefault();
    if (quitCleanupStarted) return;
    quitCleanupStarted = true;

    // unref'd so the cap itself can't hold the event loop open; app.exit()
    // bypasses before-quit/will-quit, so it's the guaranteed way out when
    // app.quit() proves unreliable.
    quitForceExitTimer = setTimeout(() => {
      quitForceExitTimer = null;
      quitCleanupDone = true;
      app.exit(0);
    }, quitCleanupTimeoutMs);
    if (typeof quitForceExitTimer.unref === "function") quitForceExitTimer.unref();

    // resolvedCliPath() is evaluated inside the async IIFE so a throw (a future
    // change to settings/CLI resolution) becomes a rejection caught below,
    // never stranding the quit. shutdown() always settles: host children are
    // SIGKILL'd within 4s and `omnigent server stop` has its own exec timeout.
    (async () => {
      const cliPath = resolvedCliPath();
      // Mac Chrome exits with its pipe anyway; Browser.close first lets it flush the profile.
      await Promise.all([serverManager.shutdown(cliPath), macChromeHost?.quitAll()]);
    })()
      .catch(() => {})
      .finally(() => {
        if (quitCleanupDone) return; // the hard cap already forced the exit
        quitCleanupDone = true;
        // Re-entering app.quit() while Electron is unwinding the prevented quit
        // can stop after before-quit, so resume on the next event-loop turn.
        setImmediate(() => {
          if (!updater.installPending) {
            app.quit();
            return;
          }
          clearQuitForceExitTimer();
          // A failed install (e.g. the user cancels the admin prompt) must not
          // leave the torn-down app running.
          autoUpdater.once("error", () => app.exit(0));
          updater.quitAndInstallIfPending();
          // Squirrel.Mac installs asynchronously and, for a bundle the user
          // can't write (root-owned install), shows an admin password prompt
          // from this process; a timed exit would kill that prompt. Elsewhere
          // the installer is spawned synchronously, so the timer only covers
          // an install() that silently declined.
          if (process.platform !== "darwin") {
            const fallback = setTimeout(() => app.exit(0), quitInstallFallbackMs);
            if (typeof fallback.unref === "function") fallback.unref();
          }
        });
      });
  });
}
