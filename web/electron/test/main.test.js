// Regression guard for how src/main.js WIRES workspace-chrome injection, run
// with `node --test` (no extra deps). The wiring itself lives in
// src/workspace-chrome.js (registerWorkspaceChromeHide registers a
// did-finish-load listener that injects the chrome-hide CSS) and its BEHAVIOR is
// unit-tested in workspace-chrome.test.js. This guards the complementary half
// that no behavior test can see: that main.js still actually INVOKES
// registerWorkspaceChromeHide(win.webContents) as live code — not removed, not
// commented out.
//
// A naive source-string match would pass even if the call were commented out
// (the text still appears in the comment), so we strip comments from the source
// before asserting. URL slashes (`https://`) are preserved by only treating a
// `//` NOT preceded by `:` as a line comment. (This cannot prove the call runs
// at runtime — only an Electron launch could — but it does catch the call being
// removed or commented out, which the behavior test in workspace-chrome.test.js
// cannot, because that test never touches main.js.)

const { describe, it } = require("node:test");
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const fs = require("node:fs");
const { pathToFileURL } = require("node:url");
const os = require("node:os");
const moduleLoader = require("node:module");
const path = require("node:path");
const v8 = require("node:v8");
const vm = require("node:vm");
const { EventEmitter } = require("node:events");

const { createRequire } = moduleLoader;
const electronStub = {
  shell: {
    openExternal: async () => {
      throw new Error("unexpected system-browser launch");
    },
  },
  safeStorage: { isEncryptionAvailable: () => false },
};
const originalLoad = moduleLoader["_load"];
moduleLoader["_load"] = function (request, ...rest) {
  if (request === "electron") return electronStub;
  return originalLoad.call(this, request, ...rest);
};

const mainSource = readFileSync(path.join(__dirname, "../src/main.js"), "utf8");
const preloadSource = readFileSync(path.join(__dirname, "../src/preload.js"), "utf8");
const setupSource = readFileSync(path.join(__dirname, "../setup/index.html"), "utf8");

const wait = (ms = 10) =>
  new Promise((resolve) => {
    setTimeout(resolve, ms);
  });

/** Poll until `condition` holds, failing after a bounded wait. */
async function until(condition, label, deadline = Date.now() + 1000) {
  if (condition()) return;
  if (Date.now() > deadline) assert.fail(`timed out waiting for ${label}`);
  await wait(2);
  await until(condition, label, deadline);
}
const urlHelpers = require("../src/url");
const { FLOATING_LAUNCH_NOTE_TIMEOUT_MS } = require("../src/floating_launch_notes");

// Stand-ins for a Databricks App and its workspace; url.test.js covers the real host rule.
const isExampleApp = (url) => urlHelpers.isHttpsSubdomainUrl(url, ["apps.example.test"]);
const APP_WORKSPACE_ORIGIN = "https://workspace.cloud.example";

// Strip block comments, then line comments (leaving `://` in URLs intact).
const liveCode = mainSource.replace(/\/\*[\s\S]*?\*\//g, "").replace(/(^|[^:])\/\/.*$/gm, "$1");

/** A fake workspace behind the real databricks-session module: `verdict` answers session-create. */
function createWorkspaceNetwork(origin, { oauth: oauthOverrides, account = {} } = {}) {
  const network = { verdict: "allow", sessionCreates: 0, browserSignIns: 0, sessionChecks: [] };
  let jar = [];
  const cookies = Object.assign(new EventEmitter(), { get: async () => jar });
  // Chromium removes the old cookie before inserting its replacement.
  const setJar = (next, cause) => {
    for (const old of jar) cookies.emit("changed", {}, old, cause, true);
    jar = next;
    for (const cookie of next) cookies.emit("changed", {}, cookie, "explicit", false);
  };
  network.cookies = cookies;
  network.removeCookie = () => setJar([], "explicit");
  const respond = (request, status, body) => {
    const res = Object.assign(new EventEmitter(), { statusCode: status, headers: {} });
    request.emit("response", res);
    if (body) res.emit("data", JSON.stringify(body));
    res.emit("end");
  };
  const verdicts = {
    // 302 to next_url; following it commits DBAUTH and lands on the app.
    allow(request) {
      request.followRedirect = () => {
        const expirationDate = Date.now() / 1000 + 3600;
        setJar([{ name: "DBAUTH", domain: new URL(origin).hostname, expirationDate }], "overwrite");
        respond(request, 200);
      };
      const next = new URL(request.url).searchParams.get("next_url");
      request.emit("redirect", 302, "GET", new URL(next, origin).href, {});
    },
    blocked: (request) =>
      respond(request, 403, {
        error_code: "403",
        message: "Source IP address: 203.0.113.7 is blocked by Databricks IP ACL for workspace: 1",
      }),
    forbidden: (request) => respond(request, 403, { error_code: "PERMISSION_DENIED" }),
  };
  const net = {
    request: ({ url }) =>
      Object.assign(new EventEmitter(), {
        url,
        setHeader() {},
        abort() {},
        end() {
          setImmediate(() => {
            network.sessionCreates++;
            verdicts[network.verdict](this);
          });
        },
      }),
  };
  const oauth = {
    isTrustedDatabricksOrigin: urlHelpers.isDatabricksOAuthServerUrl,
    getValidStoredToken: async () => "token",
    runInteractiveLogin: async () => {
      network.browserSignIns++;
      throw new Error("browser sign-in is not expected");
    },
    saveWorkspaceToken() {},
    ...oauthOverrides,
  };
  const file = path.join(__dirname, "../src/databricks-session.js");
  const realRequire = createRequire(file);
  const fakes = {
    electron: { net },
    "./databricks-oauth": oauth,
    "./databricks-account": { parseAccountFromToken: () => null, ...account },
  };
  const module = { exports: {} };
  vm.runInNewContext(
    fs.readFileSync(file, "utf8"),
    {
      module,
      URL,
      setTimeout,
      clearTimeout,
      console: { log() {}, warn() {} },
      require: (specifier) => fakes[specifier] ?? realRequire(specifier),
    },
    { filename: file },
  );
  network.ensureDatabricksSession = module.exports.ensureDatabricksSession;
  return network;
}

function loadNavigationHarness({
  isPackaged = false,
  platform,
  env = {},
  serverUrl = "https://host.example/ml/omnigents",
  savedServerUrl,
  registerFallbacks = true,
  databricksMode = "embedded",
  ensureSession = async (_ses, origin) => origin,
  normalizeServer = (url) => url,
  expandWorkspace = async (url) => url,
  // Which origins count as Databricks workspace and App hosts; the real rules by default.
  isDatabricksHost = urlHelpers.isDatabricksOAuthServerUrl,
  isDatabricksApp = urlHelpers.isDatabricksAppServerUrl,
  realBrowserRegistry = false,
  arcaPath = null,
  arcaResult = { ok: true, alreadyRunning: false },
  arcaExtendResult = { ok: true, shutdownAt: null },
  dbcertRefreshResult = { ok: true },
  dbcertSyncResult = { ok: true },
  dbcertPreflightResult = { ok: true, valid: true },
  arcaLoginResult = { ok: true },
  arcaSetupResult = { ok: true },
  arcaConsentResult,
  loadServer = async () => {},
  loadURL = null,
  managedServers = [],
  internalFeatures = false,
  cliPath = null,
  hostConnectResult = { ok: true },
  sshConnectResult = { ok: true, shownInConsole: true },
  sshPreviewVerification = null,
  serverAuthResult = { ok: true },
  managedServerNames = {},
  // A createWorkspaceNetwork() to run the real session module against.
  network = null,
  // Fakes for the real Databricks App session's discovery, browser login and token store.
  databricksApp = {},
  manifest = {},
  deleteStoredToken,
  notificationsSupported = false,
  oidc = {},
  acceptedSessions = new Set(),
  deepLinks = null,
  desktopOpenServer = null,
  localHostCli = { readLocalHostId: () => null, liveDaemonRecordFor: () => null },
  clipboardWriteText = async () => {},
  localHostNow = Date.now,
  // Chords another app holds: the fake GlobalShortcut's register returns false for them.
  refusedChords = [],
  // macOS user defaults the shell reads, e.g. { DeveloperMode: true }.
  userDefaults = null,
  // A createWorkspaceSshForwards() result to use instead of real SSH forwards.
  workspaceSshForwards = null,
} = {}) {
  const userData = fs.mkdtempSync(path.join(os.tmpdir(), "omnigent-navigation-test-"));
  if (savedServerUrl) {
    fs.writeFileSync(
      path.join(userData, "settings.json"),
      JSON.stringify({ server_url: savedServerUrl }),
    );
  }
  const listeners = new Map();
  const calls = {
    loadFile: [],
    loadURL: [],
    auth: [],
    appSignIns: [],
    appStoredTokens: [],
    manifests: [],
    progress: [],
    loading: [],
    reloads: 0,
    arcaConnects: [],
    arcaExtends: [],
    dbcertRefreshes: 0,
    dbcertSyncs: 0,
    dbcertPreflights: 0,
    arcaConsentRuns: [],
    cookiesSet: [],
    oidc: { refresh: 0, signIn: 0, signOut: 0 },
    arcaLogins: [],
    arcaLoginCancels: 0,
    arcaSetups: [],
    arcaSetupCancels: 0,
    sshConnects: [],
  };
  const pickers = [];
  const findBars = [];
  const customHeaderEditors = [];
  const ipc = new Map();
  const webRequest = {};
  const jar = new Map();
  const cookies = Object.assign(new EventEmitter(), {
    get: async ({ name } = {}) => {
      if (name && name !== "DBAUTH") return jar.has(name) ? [jar.get(name)] : [];
      return [
        {
          name: "DBAUTH",
          domain: new URL(serverUrl).hostname,
          value: "session",
          expirationDate: Date.now() / 1000 + 3600,
        },
      ];
    },
    set: async (details) => {
      calls.cookiesSet.push(details);
      jar.set(details.name, {
        name: details.name,
        value: details.value,
        domain: new URL(details.url).hostname,
        expirationDate: details.expirationDate,
      });
    },
    remove: async (url, name) => {
      calls.cookiesRemoved = [...(calls.cookiesRemoved ?? []), [url, name]];
      jar.delete(name);
    },
  });
  const defaultSession = {
    setPermissionRequestHandler(handler) {
      this.request = handler;
    },
    setPermissionCheckHandler(handler) {
      this.check = handler;
    },
    cookies: network?.cookies ?? cookies,
    webRequest: {
      onBeforeRequest: (fn) => {
        webRequest.beforeRequest = fn;
      },
      onBeforeRedirect: (fn) => {
        webRequest.beforeRedirect = fn;
      },
    },
  };
  const bannerCalls = { show: [], hide: 0 };
  const menuBuilds = []; // templates passed to Menu.buildFromTemplate
  const copyImageCalls = []; // webContents.copyImageAt(x, y) invocations
  // The reconnect overlay's behavior is unit-tested in reconnect_overlay.test.js.
  const overlay = { hint: null, shows: [], hides: 0, raises: 0, cancel: null };
  const browserRegistryCalls = { setActive: [], closeAll: [], setOpenTabSupported: [] };
  let browserRegistryDeps;
  let browserIpcDeps;
  const permissionPromptCalls = { show: [], dismiss: [] };
  let currentUrl = serverUrl;
  let windowOpenHandler = null;
  const appEvents = new Map();
  const powerMonitor = new EventEmitter();
  const connectivity = { online: true };
  const webContents = {
    id: 1,
    send: (channel, data) => calls.progress.push({ channel, data }),
    stop() {},
    reload() {
      calls.reloads++;
    },
    emitWith(eventName, event, ...args) {
      for (const listener of listeners.get(eventName) ?? []) listener(event, ...args);
    },
    removeListener(eventName, listener) {
      listeners.set(
        eventName,
        (listeners.get(eventName) ?? []).filter((fn) => fn !== listener),
      );
    },
    on(eventName, listener) {
      // Multiple modules listen on the same events (navigation fallbacks,
      // away watch, workspace bounce): keep them all, like a real emitter.
      if (!listeners.has(eventName)) listeners.set(eventName, []);
      listeners.get(eventName).push(listener);
    },
    prependListener(eventName, listener) {
      listeners.set(eventName, [listener, ...(listeners.get(eventName) ?? [])]);
    },
    emit(eventName, ...args) {
      for (const listener of listeners.get(eventName) ?? []) listener({}, ...args);
    },
    getURL: () => currentUrl,
    setWindowOpenHandler: (handler) => {
      windowOpenHandler = handler;
    },
    copyImageAt: (x, y) => copyImageCalls.push([x, y]),
  };
  const winListeners = new Map();
  const win = {
    webContents,
    contentView: { addChildView: () => {}, removeChildView: () => {} },
    isDestroyed: () => false,
    isMaximized: () => false,
    isMinimized: () => false,
    isFocused: () => true,
    restore: () => {},
    show: () => {},
    focus: () => {
      calls.focused = (calls.focused ?? 0) + 1;
    },
    getNormalBounds: () => ({ x: 0, y: 0, width: 1280, height: 860 }),
    getPosition: () => [0, 0],
    setPosition: () => {},
    maximize: () => {},
    on: (eventName, listener) => {
      if (!winListeners.has(eventName)) winListeners.set(eventName, []);
      winListeners.get(eventName).push(listener);
    },
    loadFile: (...args) => {
      calls.loadFile.push(args);
      currentUrl = `file://${args[0]}?${args[1]?.search ?? ""}`;
      return Promise.resolve();
    },
    loadURL: (...args) => {
      calls.loadURL.push(args);
      currentUrl = args[0];
      return (loadURL ?? loadServer)(...args);
    },
  };

  function createDesktopUpdater() {
    return {
      init() {},
      registerIpc() {},
      getConfig: () => ({ mode: "none", autoInstall: false, skippedVersion: null }),
      getStatus: () => ({ state: "idle" }),
      checkForUpdates: async () => {},
      installUpdateNow: () => false,
      quitAndInstallIfPending: () => false,
    };
  }

  const electron = {
    app: {
      isPackaged,
      getPath: () => userData,
      setName: () => {},
      setPath: () => {},
      setBadgeCount: () => true,
      requestSingleInstanceLock: () => true,
      on: (eventName, listener) => appEvents.set(eventName, listener),
      whenReady: () => ({ then: () => {} }),
      quit: () => {},
      exit: () => {},
      isReady: () => false,
      setAsDefaultProtocolClient: () => {},
      setAppUserModelId: () => {},
      getVersion: () => "test",
      focus: () => {},
    },
    BrowserWindow: Object.assign(
      function BrowserWindow(options) {
        if (options?.title === "Select a workspace") {
          let destroyed = false;
          const picker = Object.assign(new EventEmitter(), {
            webContents: { id: 100 + pickers.length },
            isDestroyed: () => destroyed,
            close() {
              destroyed = true;
              this.emit("closed");
            },
            loadFile: async () => {},
          });
          pickers.push(picker);
          return picker;
        }
        if (options?.title === "Custom Request Headers") {
          let destroyed = false;
          const editor = Object.assign(new EventEmitter(), {
            webContents: Object.assign(new EventEmitter(), { setWindowOpenHandler: () => {} }),
            loadedUrl: null,
            isDestroyed: () => destroyed,
            close() {
              destroyed = true;
              this.emit("closed");
            },
            loadFile: async (file) => {
              editor.loadedUrl = pathToFileURL(file).href;
            },
          });
          customHeaderEditors.push(editor);
          return editor;
        }
        if (options?.webPreferences?.preload?.endsWith("find_preload.js")) {
          let destroyed = false;
          const bar = Object.assign(new EventEmitter(), {
            webContents: {
              sent: [],
              send: (channel, data) => bar.webContents.sent.push({ channel, data }),
            },
            focused: false,
            isFocused: () => bar.focused,
            focus: () => {
              bar.focused = true;
            },
            show: () => {},
            setBounds: () => {},
            isDestroyed: () => destroyed,
            close() {
              destroyed = true;
              this.emit("closed");
            },
            loadFile: async () => {},
          });
          findBars.push(bar);
          return bar;
        }
        (calls.windowOptions ??= []).push(options);
        return win;
      },
      {
        fromWebContents: (sender) => (sender === webContents ? win : null),
        getFocusedWindow: () => null,
        getAllWindows: () => [],
      },
    ),
    WebContentsView: function WebContentsView(opts) {
      return electron.createWebContentsView(opts);
    },
    Menu: {
      buildFromTemplate: (template) => {
        menuBuilds.push(template);
        return {
          template,
          popup: () => {},
          closePopup: () => {},
          getMenuItemById: (id) => {
            const find = (items) => {
              for (const item of items ?? []) {
                if (item.id === id) return item;
                const nested = Array.isArray(item.submenu) ? find(item.submenu) : null;
                if (nested) return nested;
              }
              return null;
            };
            return find(template);
          },
        };
      },
      setApplicationMenu: (menu) => {
        calls.appMenu = menu;
      },
      getApplicationMenu: () => calls.appMenu ?? null,
    },
    Notification: Object.assign(
      function Notification(options) {
        calls.notifications = [...(calls.notifications ?? []), options];
        const notification = Object.assign(new EventEmitter(), { show: () => {} });
        calls.shownNotifications = [...(calls.shownNotifications ?? []), new WeakRef(notification)];
        return notification;
      },
      { isSupported: () => notificationsSupported },
    ),
    clipboard: { writeText: (text) => clipboardWriteText(text) },
    dialog: {},
    globalShortcut: {
      register: (accelerator, press) => {
        (calls.globalShortcuts ??= []).push(["register", accelerator]);
        (calls.presses ??= new Map()).set(accelerator, press);
        return !refusedChords.includes(accelerator);
      },
      unregister: (accelerator) => (calls.globalShortcuts ??= []).push(["unregister", accelerator]),
    },
    ipcMain: { handle: (name, fn) => ipc.set(name, fn), on: (name, fn) => ipc.set(name, fn) },
    nativeImage: { createFromPath: () => ({ isEmpty: () => true }) },
    nativeTheme: { shouldUseDarkColors: false, on: () => {} },
    net: { isOnline: () => connectivity.online },
    powerMonitor,
    screen: {},
    session: { defaultSession },
    shell: {},
    systemPreferences: userDefaults ? { getUserDefault: (key) => userDefaults[key] } : {},
  };

  const localRequires = {
    "./desktop_updater": { createDesktopUpdater },
    "./ssh_connect_window": {
      createSshConnectFlow: () => ({
        run: async (_parentWin, sshServerUrl, destination) => {
          calls.sshConnects.push({ serverUrl: sshServerUrl, destination });
          return sshConnectResult;
        },
      }),
    },
    "./connection_loading": {
      createConnectionLoading: () => ({
        show: (_win, attempt, label) => calls.loading.push({ action: "show", attempt, label }),
        hide: (_win, attempt) => calls.loading.push({ action: "hide", attempt }),
      }),
    },
    "./update_overlay": {
      createUpdateOverlay: () => ({
        ensureOverlay: () => {
          calls.overlays = (calls.overlays ?? 0) + 1;
        },
        registerIpc: () => {},
      }),
    },
    "./localhost_cors": {
      isLocalhostUrl: require("../src/localhost_cors").isLocalhostUrl,
      // main.js binds this at load, so record the call instead of swapping it.
      registerLocalhostCors: (...args) => {
        calls.localhostCors = args;
      },
    },
    "./browserPermissionPrompt": {
      createBrowserPermissionPrompt: () => ({
        show: async (options) => {
          permissionPromptCalls.show.push(options);
          return "deny";
        },
        dismiss: (parent) => permissionPromptCalls.dismiss.push(parent),
        registerIpc() {},
      }),
    },
    "./url": {
      ...urlHelpers,
      normalizeUrl: normalizeServer,
      expandDatabricksWorkspaceUrl: expandWorkspace,
      isDatabricksOAuthServerUrl: isDatabricksHost,
      isDatabricksAppServerUrl: isDatabricksApp,
      fetchServerManifest: async (url) => {
        calls.manifests.push(url);
        return manifest;
      },
      PRE_MANIFEST_BASELINE: {},
    },
    "./managed_preferences": {
      ...require("../src/managed_preferences"),
      getManagedServerUrls: () => managedServers,
      getDatabricksInternalFeaturesEnabled: () => internalFeatures,
      getManagedServerNames: () => managedServerNames,
    },
    "./deepLink": deepLinks ?? {
      parseOmnigentDeepLink: () => null,
      chooseDeepLinkStrategy: () => null,
    },
    "./workspace-chrome": { registerWorkspaceChromeHide: () => {} },
    // Never probe for or spawn a real arca from tests.
    "./arca": {
      ...require("../src/arca"),
      resolveArcaPath: () => arcaPath,
      resolveArcaPathAsync: async () => arcaPath,
      runArcaExtend: async (mode) => {
        calls.arcaExtends.push(mode);
        return typeof arcaExtendResult === "function" ? arcaExtendResult(mode) : arcaExtendResult;
      },
      runDbcertRefresh: async (options) => {
        calls.dbcertRefreshes += 1;
        return typeof dbcertRefreshResult === "function"
          ? dbcertRefreshResult(options)
          : dbcertRefreshResult;
      },
      runDbcertArcaSync: async () => {
        calls.dbcertSyncs += 1;
        return typeof dbcertSyncResult === "function" ? dbcertSyncResult() : dbcertSyncResult;
      },
      checkDbcert: async () => {
        calls.dbcertPreflights += 1;
        return typeof dbcertPreflightResult === "function"
          ? dbcertPreflightResult()
          : dbcertPreflightResult;
      },
      isExecutableFile: (p) => p === arcaPath,
      startArcaConnect: (url) => {
        calls.arcaConnects.push(url);
        const result = typeof arcaResult === "function" ? arcaResult(url) : arcaResult;
        return { command: "arca ssh", promise: Promise.resolve(result), cancel: () => {} };
      },
      startArcaLogin: (url) => {
        calls.arcaLogins.push(url);
        const result =
          typeof arcaLoginResult === "function" ? arcaLoginResult(url) : arcaLoginResult;
        return {
          promise: Promise.resolve(result),
          cancel: () => {
            calls.arcaLoginCancels += 1;
          },
        };
      },
    },
    "./arca_onboarding": {
      ...require("../src/arca_onboarding"),
      startArcaSetup: (url) => {
        calls.arcaSetups.push(url);
        const result =
          typeof arcaSetupResult === "function" ? arcaSetupResult(url) : arcaSetupResult;
        return {
          promise: Promise.resolve(result),
          cancel: () => {
            calls.arcaSetupCancels += 1;
          },
        };
      },
    },
    "./databricks-session": {
      ensureDatabricksSession: (...args) => {
        calls.auth.push(args);
        return (network?.ensureDatabricksSession ?? ensureSession)(...args);
      },
    },
    "./databricks-app-session": {
      ...require("../src/databricks-app-session"),
      createDatabricksAppSession: (deps) =>
        require("../src/databricks-app-session").createDatabricksAppSession({
          ...deps,
          discoverWorkspace: async () => APP_WORKSPACE_ORIGIN,
          login: async (workspaceOrigin) => {
            calls.appSignIns.push(workspaceOrigin);
            const expiresAt = Math.floor(Date.now() / 1000) + 3600;
            return {
              tokens: { access_token: "app-token", expires_at: expiresAt },
              issuerOrigin: workspaceOrigin,
            };
          },
          storedToken: async (origin) => {
            calls.appStoredTokens.push(origin);
            throw Object.assign(new Error("none"), { errorCode: "NO_STORED_TOKEN" });
          },
          saveToken() {},
          loadToken: () => null,
          ...databricksApp,
        }),
    },
    "./databricks-oauth": {
      deleteStoredToken: (origin) => {
        deleteStoredToken?.(origin);
        calls.forgottenTokens = [...(calls.forgottenTokens ?? []), origin];
      },
      whenRefreshSettled: async () => {},
      expireStoredAccessToken: () => false,
      removeStoredRefreshToken: () => false,
    },
    "./oidc-credentials": {
      ...require("../src/oidc-credentials"),
      refreshSession: async (...args) => {
        calls.oidc.refresh++;
        if (!oidc.refresh) throw Object.assign(new Error("none"), { code: "NO_STORED_TOKEN" });
        return oidc.refresh(...args);
      },
      signInWithBrowser: async (...args) => {
        calls.oidc.signIn++;
        if (!oidc.signIn) throw new Error("unexpected browser sign-in");
        return oidc.signIn(...args);
      },
      signOut: async () => {
        calls.oidc.signOut++;
      },
      removeStoredGrant: () => false,
    },
    "./oidc-auth": {
      createOidcAuth: (options) =>
        require("../src/oidc-auth").createOidcAuth({
          ...options,
          // /v1/me accepts exactly the session tokens the test allows.
          fetchFn: async (_url, init) => ({
            status: acceptedSessions.has(init.headers.Cookie.split("=")[1]) ? 200 : 401,
          }),
        }),
    },
    "./databricks-auth": {
      ...require("../src/databricks-auth"),
      createDatabricksAuth(options) {
        const auth = require("../src/databricks-auth").createDatabricksAuth(options);
        return {
          ...auth,
          checkSession(...args) {
            const pending = auth.checkSession(...args);
            network?.sessionChecks?.push(pending);
            return pending;
          },
        };
      },
      readDatabricksAuthMode: () => databricksMode,
    },
    // The bounce's behavior is unit-tested in workspace-root-bounce.test.js;
    // stubbed here because it would call into the stubbed ./url module. The
    // away banner is intentionally NOT stubbed: its wiring through
    // createWindow is what the behavior test below exercises.
    "./workspace-root-bounce": { registerWorkspaceRootBounce: () => {} },
    "./return_banner": {
      createReturnBanner: () => ({
        ensureBanner: () => {},
        show: (bannerWin, returnUrl) => bannerCalls.show.push({ win: bannerWin, returnUrl }),
        hide: () => bannerCalls.hide++,
        registerIpc: () => {},
      }),
    },
    "./reconnect_overlay": {
      createReconnectOverlay: ({ onCancel }) => {
        overlay.cancel = () => onCancel(win);
        return {
          show: (_win, hint) => {
            overlay.hint = hint;
            overlay.shows.push(hint);
          },
          hide: () => {
            if (overlay.hint !== null) overlay.hides++;
            overlay.hint = null;
          },
          isShown: () => overlay.hint !== null,
          raise: () => overlay.raises++,
          registerIpc: () => {},
        };
      },
    },
    "./browserViewRegistry": realBrowserRegistry
      ? require("../src/browserViewRegistry")
      : {
          createBrowserViewRegistry: (deps) => {
            browserRegistryDeps = deps;
            return {
              closeAll: (reason) => browserRegistryCalls.closeAll.push(reason),
              setActive: (conversationId) => browserRegistryCalls.setActive.push(conversationId),
              setRecentSessionSwitchSupported: () => {},
              setOpenTabSupported: (supported) =>
                browserRegistryCalls.setOpenTabSupported.push(supported),
              setForwardedChords: () => {},
              holdForwardedChords: () => {},
              releaseForwardedChords: () => {},
              activeConversationId: () => null,
            };
          },
        },
    "./browserViewBounds": realBrowserRegistry
      ? require("../src/browserViewBounds")
      : {
          createBrowserViewBoundsController: () => ({ attach: () => {}, detach: () => {} }),
        },
    "./browserIpc": {
      registerBrowserIpc: (deps) => {
        browserIpcDeps = deps;
      },
    },
    "./macChromeAgentIpc": { registerMacChromeAgentIpc: () => {} },
    "./session-expiry": require("../src/session-expiry"),
    "./popupPolicy": {
      decideWindowOpen: () => ({ kind: "ignore" }),
      stripCrossOriginOpenerHeaders: () => {},
      WEB_SCHEMES: new Set(),
    },
    "./hostIdentity": {
      ...require("../src/hostIdentity"),
      isHostThisMachine: (input) =>
        require("../src/hostIdentity").isHostThisMachine(input, localHostCli),
      createHostThisMachineChecker: () =>
        require("../src/hostIdentity").createHostThisMachineChecker({
          cli: localHostCli,
          now: localHostNow,
        }),
    },
    "./omnigent_cli": {
      isExecutableFile: () => false,
      resolveCliPath: () => (cliPath ? { path: cliPath } : null),
      cliCommandParts: require("../src/omnigent_cli").cliCommandParts,
      normalizeServerUrl: require("../src/omnigent_cli").normalizeServerUrl,
      localHostId: () => "host_test",
      getCliStatus: () => ({ installed: false }),
    },
    "./server_manager": {
      shutdown: async () => {},
      onChange: () => {},
      ensureServerAuth: async (...args) =>
        typeof serverAuthResult === "function" ? serverAuthResult(...args) : serverAuthResult,
      ensureHostConnected: async (...args) =>
        typeof hostConnectResult === "function" ? hostConnectResult(...args) : hostConnectResult,
      restartHost: async () => ({ ok: true }),
      disconnectHost: async () => ({ ok: true }),
      startLocalServer: async () => ({ ok: false }),
    },
  };

  if (desktopOpenServer) {
    localRequires["./desktopOpenServer"] = { startDesktopOpenServer: desktopOpenServer };
  }

  if (workspaceSshForwards) {
    localRequires["./workspaceSshForwards"] = {
      createWorkspaceSshForwards: () => workspaceSshForwards,
    };
  }

  if (sshPreviewVerification) {
    localRequires["./sshPreviewIdentity"] = {
      verifySshPreviewIdentity: sshPreviewVerification,
    };
  }

  if (arcaConsentResult !== undefined) {
    localRequires["./arca_connect_window"] = {
      createArcaConnectFlow: (deps) => ({
        run: async (_parentWin, consentServerUrl, options) => {
          calls.arcaConsentRuns.push({ serverUrl: consentServerUrl, options });
          const consent =
            typeof arcaConsentResult === "function"
              ? await arcaConsentResult(consentServerUrl, options)
              : arcaConsentResult;
          if (consent?.ok !== true) return consent;
          const connect = deps.startConnect(consentServerUrl, () => {});
          return { ...(await connect.promise), shownInConsole: true };
        },
      }),
    };
  }

  const mainPath = path.join(__dirname, "../src/main.js");
  const mainRequire = createRequire(mainPath);
  const source =
    fs.readFileSync(mainPath, "utf8") +
    "\nmodule.exports.sshHosts = sshHosts;" +
    "\nmodule.exports.panelTestApi = { activeWindow, mainWindows, enqueueDeepLink, floatingComposer, floatingComposerPanelIsCurrent, closePanelsOnSignIn, loadSetupPage, beginConnectionAttempt, openFloatingComposerFromShortcut, focusAfterBrowserSignIn };" +
    "\nmodule.exports.quitStarted = () => quitConfirmation.quitStarted();" +
    "\nmodule.exports.startDesktopOpenListener = startDesktopOpenListener;" +
    "\nmodule.exports.setBrowserHandoffTimeoutMs = (ms) => { browserHandoffTimeoutMs = ms; };" +
    "\nmodule.exports.registerConversationShownReset = registerConversationShownReset;" +
    "\nmodule.exports.registerLocalhostAccess = registerLocalhostAccess;" +
    "\nmodule.exports.attachContextMenu = attachContextMenu;" +
    "\nmodule.exports.notificationTestApi = { retainedNotifications: () => retainedNotifications, maxRetainedNotifications: () => MAX_RETAINED_NOTIFICATIONS };" +
    "\nmodule.exports.testApi = { handleDeepLink, buildMenu, openFindBar, signOutOfServer, createWindow, createBrowserRegistryForWindow, loadServerUrl, loadSetupPage, pinWindow, setWindowServerUrl, startArcaHostConnect, pickWorkspaceForBridge, registerIpc, registerPermissions, registerSessionExpiryAccess, registerNavigationFallbacks, windows, SETUP_PAGE, SERVER_SELECTOR_V2_PAGE, disposeAuth: () => { databricksAuth?.dispose(); oidcAuth?.dispose(); for (const watch of awayWatches.values()) watch.dispose(); }, setAwayBannerDelayMs: (ms) => { awayBannerDelayMs = ms; }, setReconnectDelaysMs: (delays) => { reconnectDelaysMs = delays; }, reconnectDelaysMs: () => reconnectDelaysMs, setReconnectSlowDelayMs: (ms) => { reconnectSlowDelayMs = ms; }, reconnectSlowDelayMs: () => reconnectSlowDelayMs, setBlockedHintDelayMs: (ms) => { blockedHintDelayMs = ms; }, blockedHintDelayMs: () => blockedHintDelayMs, setServerResponseTimeoutMs: (ms) => { serverResponseTimeoutMs = ms; }, serverResponseTimeoutMs: () => serverResponseTimeoutMs, cancelReconnect };";
  const module = { exports: {} };
  const sandbox = {
    __dirname: path.dirname(mainPath),
    __filename: mainPath,
    AbortController,
    AbortSignal,
    Buffer,
    URL,
    URLSearchParams,
    clearInterval,
    clearTimeout,
    console,
    module,
    process: {
      ...process,
      // Pinned so the default selector page does not depend on the test machine.
      platform: platform ?? (internalFeatures ? "darwin" : "linux"),
      env: { ...process.env, OMNIGENT_SERVER_SELECTOR_V2: "", ...env },
    },
    require: (specifier) => {
      if (specifier === "electron") return electron;
      if (specifier === "electron-updater") return { autoUpdater: {} };
      if (specifier in localRequires) return localRequires[specifier];
      return mainRequire(specifier);
    },
    setInterval,
    setTimeout,
  };

  vm.runInNewContext(source, sandbox, { filename: mainPath });
  const api = module.exports.testApi;
  Object.assign(api, module.exports.panelTestApi);
  Object.assign(api, module.exports.notificationTestApi);
  api.quitStarted = module.exports.quitStarted;
  api.startDesktopOpenListener = module.exports.startDesktopOpenListener;
  api.setBrowserHandoffTimeoutMs = module.exports.setBrowserHandoffTimeoutMs;
  api.registerConversationShownReset = module.exports.registerConversationShownReset;
  api.registerLocalhostAccess = module.exports.registerLocalhostAccess;
  api.attachContextMenu = module.exports.attachContextMenu;
  api.windows.set(win, {
    origin: new URL(serverUrl).origin,
    serverUrl,
    ephemeral: false,
    badgeCount: 0,
    browserRegistry: { closeAll: () => {} },
  });
  if (registerFallbacks) api.registerNavigationFallbacks(win);

  return {
    api,
    sshHosts: module.exports.sshHosts,
    calls,
    overlay,
    bannerCalls,
    browserRegistryCalls,
    menuBuilds,
    copyImageCalls,
    browserRegistryDeps: () => browserRegistryDeps,
    browserIpcDeps: () => browserIpcDeps,
    permissionPromptCalls,
    electron,
    powerMonitor,
    connectivity,
    ipc,
    webRequest,
    webContents,
    settingsPath: path.join(userData, "settings.json"),
    pickers,
    findBars,
    customHeaderEditors,
    emit: (eventName, ...args) => webContents.emit(eventName, ...args),
    emitWindow: (eventName) => {
      for (const listener of winListeners.get(eventName) ?? []) listener();
    },
    hasListener: (eventName) => listeners.has(eventName),
    windowOpen: (details) => windowOpenHandler(details),
    setUrl: (url) => {
      currentUrl = url;
    },
    win,
    cleanup: () => {
      // Network failures retry until they succeed; a closed window would stop them.
      api.cancelReconnect(win);
      api.disposeAuth();
      api.windows.clear();
      fs.rmSync(userData, { recursive: true, force: true });
    },
  };
}

describe("Arca extend IPC", () => {
  it("rejects a second extension until the first finishes", async (t) => {
    let finish;
    const pending = new Promise((resolve) => {
      finish = resolve;
    });
    const serverUrl = "https://workspace.cloud.databricks.com/omnigent";
    const h = loadNavigationHarness({
      serverUrl,
      internalFeatures: true,
      arcaExtendResult: () => pending,
    });
    t.after(h.cleanup);
    h.api.registerIpc();
    const extend = h.ipc.get("omnigent:arca-extend");
    const event = { sender: h.webContents, senderFrame: { url: serverUrl } };
    const first = extend(event, "overnight");
    assert.match((await extend(event, "workweek")).error, /already in progress/);
    assert.deepEqual(h.calls.arcaExtends, ["overnight"]);
    finish({ ok: true, shutdownAt: null });
    assert.equal((await first).ok, true);
    assert.equal((await extend(event, "workweek")).ok, true);
    assert.deepEqual(h.calls.arcaExtends, ["overnight", "workweek"]);
  });
  it("accepts only the connected page's pinned origin and managed server", async (t) => {
    const serverUrl = "https://workspace.cloud.databricks.com/omnigent";
    const h = loadNavigationHarness({ serverUrl, internalFeatures: true });
    t.after(h.cleanup);
    h.api.registerIpc();
    const extend = h.ipc.get("omnigent:arca-extend");
    const features = h.ipc.get("omnigent:get-desktop-features");
    const event = { sender: h.webContents, senderFrame: { url: serverUrl } };
    assert.deepEqual(
      // A copy in this realm: the handler's nested values come from the harness's context.
      JSON.parse(JSON.stringify(features(event))),
      {
        databricksInternalFeatures: true,
        canExtendArca: true,
        canRefreshDbcert: true,
        arcaPreviewRecovery: true,
        // Managed-feature fixtures simulate macOS on every test host.
        chromeCookieImport: true,
        sshLocalhostPreview: true,
        trustedRemoteLocalhostPreview: true,
        floatingComposer: true,
        floatingComposerShortcut: true,
        terminalLocalPaths: { version: 1 },
      },
    );
    assert.deepEqual(await extend(event, "overnight"), { ok: true, shutdownAt: null });
    assert.deepEqual(h.calls.arcaExtends, ["overnight"]);
    assert.equal((await extend(event, "default")).ok, false);
    assert.equal((await extend(event, ["overnight"])).ok, false);
    await assert.rejects(
      extend({ ...event, senderFrame: { url: "https://evil.example" } }, "workweek"),
      /connected server page/,
    );
    assert.equal(features({ ...event, senderFrame: { url: "https://evil.example" } }), null);
    h.setUrl("https://evil.example");
    await assert.rejects(extend(event, "workweek"), /connected server page/);
    assert.deepEqual(h.calls.arcaExtends, ["overnight"]);
  });

  it("rejects Arca extension when the desktop feature is disabled", async (t) => {
    const h = loadNavigationHarness({
      serverUrl: "https://workspace.cloud.databricks.com/omnigent",
    });
    t.after(h.cleanup);
    h.api.registerIpc();
    const event = { sender: h.webContents, senderFrame: { url: h.webContents.getURL() } };
    assert.equal(h.ipc.get("omnigent:get-desktop-features")(event).canExtendArca, false);
    const result = await h.ipc.get("omnigent:arca-extend")(event, "overnight");
    assert.equal(result.ok, false);
    assert.deepEqual(h.calls.arcaExtends, []);
  });

  it("rejects Arca extension on a local server even with managed features", async (t) => {
    const h = loadNavigationHarness({ serverUrl: "http://localhost:6767", internalFeatures: true });
    t.after(h.cleanup);
    h.api.registerIpc();
    const event = { sender: h.webContents, senderFrame: { url: h.webContents.getURL() } };
    assert.equal(h.ipc.get("omnigent:get-desktop-features")(event).canExtendArca, false);
    assert.equal((await h.ipc.get("omnigent:arca-extend")(event, "overnight")).ok, false);
    assert.deepEqual(h.calls.arcaExtends, []);
  });
});

describe("dbcert refresh IPC", () => {
  const serverUrl = "https://workspace.cloud.databricks.com/omnigent";

  it("shares one sign-in between concurrent clicks", async (t) => {
    let finish;
    const refreshOptions = [];
    const pending = new Promise((resolve) => {
      finish = resolve;
    });
    const h = loadNavigationHarness({
      serverUrl,
      internalFeatures: true,
      dbcertRefreshResult: (options) => {
        refreshOptions.push({ ...options });
        return pending;
      },
    });
    t.after(h.cleanup);
    h.api.registerIpc();
    const refresh = h.ipc.get("omnigent:dbcert-refresh");
    const event = { sender: h.webContents, senderFrame: { url: serverUrl } };
    const first = refresh(event, { skipArcaSync: true });
    const second = refresh(event, { skipArcaSync: true });
    finish({ ok: true });
    assert.deepEqual(await Promise.all([first, second]), [{ ok: true }, { ok: true }]);
    assert.equal(h.calls.dbcertRefreshes, 1);
    assert.deepEqual(await refresh(event), { ok: true });
    assert.equal(h.calls.dbcertRefreshes, 2);
    assert.deepEqual(refreshOptions, [{ skipArcaSync: true }, { skipArcaSync: true }]);
    assert.equal(h.calls.dbcertSyncs, 1);
  });

  for (const localFirst of [false, true]) {
    it(`shares renewal but preserves host sync (local-first=${localFirst})`, async (context) => {
      let finishRenewal;
      let finishSync;
      const pendingRenewal = new Promise((resolve) => {
        finishRenewal = resolve;
      });
      const pendingSync = new Promise((resolve) => {
        finishSync = resolve;
      });
      const harness = loadNavigationHarness({
        serverUrl,
        internalFeatures: true,
        dbcertRefreshResult: () => pendingRenewal,
        dbcertSyncResult: () => pendingSync,
      });
      context.after(harness.cleanup);
      harness.api.registerIpc();
      const refresh = harness.ipc.get("omnigent:dbcert-refresh");
      const event = { sender: harness.webContents, senderFrame: { url: serverUrl } };
      const first = refresh(event, { skipArcaSync: localFirst });
      const second = refresh(event, { skipArcaSync: !localFirst });
      const anotherHost = refresh(event);
      let hostDone = false;
      anotherHost.then(() => {
        hostDone = true;
      });
      assert.equal(harness.calls.dbcertRefreshes, 1);
      assert.equal(harness.calls.dbcertSyncs, 0);
      finishRenewal({ ok: true });
      assert.deepEqual(await (localFirst ? first : second), { ok: true });
      assert.equal(harness.calls.dbcertSyncs, 1);
      assert.equal(hostDone, false);
      let lateLocalResult;
      const lateLocal = refresh(event, { skipArcaSync: true }).then((result) => {
        lateLocalResult = result;
        return result;
      });
      await new Promise((resolve) => {
        setImmediate(resolve);
      });
      assert.deepEqual(lateLocalResult, { ok: true });
      assert.equal(hostDone, false);
      finishSync({ ok: true });
      assert.deepEqual(await Promise.all([first, second, anotherHost, lateLocal]), [
        { ok: true },
        { ok: true },
        { ok: true },
        { ok: true },
      ]);
      assert.equal(harness.calls.dbcertRefreshes, 1);
      assert.deepEqual(await refresh(event), { ok: true });
      assert.equal(harness.calls.dbcertRefreshes, 2);
    });
  }

  for (const renewalFails of [false, true]) {
    it(`surfaces a joined refresh failure without another sign-in (renewal=${renewalFails})`, async (context) => {
      let finish;
      const failure = { ok: false, error: renewalFails ? "Sign-in canceled" : "Sync failed" };
      const pending = new Promise((resolve) => {
        finish = resolve;
      });
      const harness = loadNavigationHarness({
        serverUrl,
        internalFeatures: true,
        dbcertRefreshResult: () => pending,
        dbcertSyncResult: failure,
      });
      context.after(harness.cleanup);
      harness.api.registerIpc();
      const refresh = harness.ipc.get("omnigent:dbcert-refresh");
      const event = { sender: harness.webContents, senderFrame: { url: serverUrl } };
      const local = refresh(event, { skipArcaSync: true });
      const host = refresh(event);
      finish(renewalFails ? failure : { ok: true });
      assert.deepEqual(await local, renewalFails ? failure : { ok: true });
      assert.deepEqual(await host, failure);
      assert.equal(harness.calls.dbcertRefreshes, 1);
      assert.equal(harness.calls.dbcertSyncs, renewalFails ? 0 : 1);
    });
  }

  it("refuses pages other than the connected server's", async (t) => {
    const h = loadNavigationHarness({ serverUrl, internalFeatures: true });
    t.after(h.cleanup);
    h.api.registerIpc();
    await assert.rejects(
      h.ipc.get("omnigent:dbcert-refresh")({
        sender: h.webContents,
        senderFrame: { url: "https://evil.example" },
      }),
      /connected server page/,
    );
    assert.equal(h.calls.dbcertRefreshes, 0);
    await assert.rejects(
      h.ipc.get("omnigent:dbcert-check")({
        sender: h.webContents,
        senderFrame: { url: "https://evil.example" },
      }),
      /connected server page/,
    );
    assert.equal(h.calls.dbcertPreflights, 0);
  });

  it("shares status checks without starting sign-in", async (t) => {
    let finish;
    const pending = new Promise((resolve) => {
      finish = resolve;
    });
    const h = loadNavigationHarness({
      serverUrl,
      internalFeatures: true,
      dbcertPreflightResult: () => pending,
    });
    t.after(h.cleanup);
    h.api.registerIpc();
    const event = { sender: h.webContents, senderFrame: { url: serverUrl } };
    const check = h.ipc.get("omnigent:dbcert-check");
    const first = check(event);
    const second = check(event);
    assert.equal(h.calls.dbcertRefreshes, 0);
    assert.equal(h.calls.dbcertPreflights, 1);
    finish({ ok: true, valid: false });
    assert.deepEqual(await Promise.all([first, second]), [
      { ok: true, valid: false },
      { ok: true, valid: false },
    ]);
    assert.deepEqual(await check(event), { ok: true, valid: false });
    assert.equal(h.calls.dbcertPreflights, 2);
    assert.equal(h.calls.dbcertRefreshes, 0);
  });

  it("rechecks pending status after renewal without clearing fresh verification", async (context) => {
    let finishStaleCheck;
    let finishFreshCheck;
    const pendingChecks = [
      new Promise((resolve) => {
        finishStaleCheck = resolve;
      }),
      new Promise((resolve) => {
        finishFreshCheck = resolve;
      }),
    ];
    const harness = loadNavigationHarness({
      serverUrl,
      internalFeatures: true,
      dbcertPreflightResult: () => pendingChecks.shift(),
    });
    context.after(harness.cleanup);
    harness.api.registerIpc();
    const event = { sender: harness.webContents, senderFrame: { url: serverUrl } };
    const check = harness.ipc.get("omnigent:dbcert-check");
    let staleResult;
    const stale = check(event).then((result) => {
      staleResult = result;
      return result;
    });
    assert.deepEqual(
      await harness.ipc.get("omnigent:dbcert-refresh")(event, { skipArcaSync: true }),
      { ok: true },
    );
    const fresh = check(event);
    assert.equal(harness.calls.dbcertPreflights, 2);
    finishStaleCheck({ ok: true, valid: false });
    await new Promise((resolve) => {
      setImmediate(resolve);
    });
    assert.equal(staleResult, undefined);
    const joined = check(event);
    assert.equal(harness.calls.dbcertPreflights, 2);
    finishFreshCheck({ ok: true, valid: true });
    assert.deepEqual(await Promise.all([stale, fresh, joined]), [
      { ok: true, valid: true },
      { ok: true, valid: true },
      { ok: true, valid: true },
    ]);
  });

  for (const [what, options] of [
    ["a local server", { serverUrl: "http://localhost:6767", internalFeatures: true }],
    ["a machine without managed features", { serverUrl }],
  ]) {
    it(`refuses ${what}`, async (t) => {
      const h = loadNavigationHarness(options);
      t.after(h.cleanup);
      h.api.registerIpc();
      const event = { sender: h.webContents, senderFrame: { url: h.webContents.getURL() } };
      assert.equal(h.ipc.get("omnigent:get-desktop-features")(event).canRefreshDbcert, false);
      assert.equal((await h.ipc.get("omnigent:dbcert-refresh")(event)).ok, false);
      assert.equal(h.calls.dbcertRefreshes, 0);
      assert.equal((await h.ipc.get("omnigent:dbcert-check")(event)).ok, false);
      assert.equal(h.calls.dbcertPreflights, 0);
    });
  }
});

describe("Arca auto-connect wiring", () => {
  const workspace = "https://workspace.cloud.databricks.com/omnigent";
  const arcaPath = "/usr/local/bin/arca";
  const tick = () =>
    new Promise((resolve) => {
      setImmediate(resolve);
    });
  const enableFeature = (h) =>
    fs.writeFileSync(h.settingsPath, JSON.stringify({ arca_auto_connect: true }));

  it("connects Arca once per launch after loading a managed server", async (t) => {
    const h = loadNavigationHarness({ serverUrl: workspace, databricksMode: "browser", arcaPath });
    t.after(h.cleanup);
    enableFeature(h);
    await h.api.loadServerUrl(h.win, workspace);
    await tick();
    await h.api.loadServerUrl(h.win, workspace);
    await tick();
    assert.deepEqual(h.calls.arcaConnects, [workspace]);
    assert.deepEqual(h.calls.arcaSetups, []);
  });

  it("connects from an existing server without running onboarding setup", async (t) => {
    const h = loadNavigationHarness({
      serverUrl: workspace,
      databricksMode: "browser",
      internalFeatures: true,
      arcaPath,
      arcaConsentResult: { ok: true },
      arcaResult: { ok: true, alreadyRunning: false },
    });
    t.after(h.cleanup);
    h.api.registerIpc();
    const result = await h.ipc.get("omnigent:arca-connect")({
      sender: h.webContents,
      senderFrame: { url: workspace },
    });
    assert.equal(result.ok, true);
    assert.equal(result.alreadyRunning, false);
    assert.deepEqual(h.calls.arcaConnects, [workspace]);
    assert.deepEqual(h.calls.arcaSetups, []);
  });

  for (const errorKind of ["omni-auth", "timeout"]) {
    it(`preserves existing connect recovery for a passive ${errorKind} without onboarding setup`, async (t) => {
      let finishPassive;
      let attempts = 0;
      const h = loadNavigationHarness({
        serverUrl: workspace,
        databricksMode: "browser",
        internalFeatures: true,
        arcaPath,
        arcaConsentResult: { ok: true },
        arcaResult: () =>
          ++attempts === 1
            ? new Promise((resolve) => {
                finishPassive = resolve;
              })
            : { ok: true },
      });
      t.after(h.cleanup);
      h.api.registerIpc();
      enableFeature(h);
      await h.api.loadServerUrl(h.win, workspace);
      await until(() => h.calls.arcaConnects.length === 1, "passive Arca connection");

      const requested = h.ipc.get("omnigent:arca-connect")({
        sender: h.webContents,
        senderFrame: { url: workspace },
      });
      assert.deepEqual(h.calls.arcaConsentRuns, []);
      assert.deepEqual(h.calls.arcaSetups, []);
      finishPassive({ ok: false, errorKind, error: "Browser sign-in did not complete." });

      const recovered = errorKind === "omni-auth";
      assert.equal((await requested).ok, recovered);
      assert.deepEqual(
        h.calls.arcaConsentRuns,
        recovered ? [{ serverUrl: workspace, options: undefined }] : [],
      );
      assert.deepEqual(h.calls.arcaSetups, []);
      assert.deepEqual(h.calls.arcaConnects, recovered ? [workspace, workspace] : [workspace]);
    });
  }

  it("keeps one Arca host for a pick whose sign-in moves to the workspace host", async (t) => {
    const picked = "https://accounts.cloud.databricks.com/omnigent?o=123";
    const workspaceOrigin = new URL(workspace).origin;
    const options = {
      databricksMode: "browser",
      arcaPath: "/usr/local/bin/arca",
      internalFeatures: true,
      ensureSession: async () => workspaceOrigin,
    };
    const h = loadNavigationHarness({ ...options, serverUrl: picked });
    t.after(h.cleanup);
    h.api.registerIpc();
    const setupEvent = {
      sender: h.webContents,
      senderFrame: { url: `file://${h.api.SETUP_PAGE}` },
    };
    // Onboarding connects Arca to the pick, then opens it; sign-in lands on the workspace host.
    const setupPage = { send() {}, once() {}, removeListener() {}, isDestroyed: () => false };
    const connected = await h.ipc.get("omnigent:connect-runner")(
      { sender: setupPage, senderFrame: setupEvent.senderFrame },
      picked,
      "remote",
    );
    assert.equal(connected.ok, true);
    assert.equal(JSON.parse(fs.readFileSync(h.settingsPath, "utf8")).arca_auto_connect, true);
    await h.ipc.get("omnigent:set-server-url")(setupEvent, picked);
    await tick();
    assert.deepEqual(h.calls.arcaConnects, [picked]);
    // The onboarding runner follows the window to the workspace host.
    const take = h.ipc.get("omnigent:take-onboarding-runner");
    assert.equal(take({ sender: h.webContents, senderFrame: { url: workspace } }), "remote");

    // Next launch opens the saved workspace host, and Arca still targets the pick.
    const relaunched = loadNavigationHarness({ ...options, serverUrl: workspace });
    t.after(relaunched.cleanup);
    fs.copyFileSync(h.settingsPath, relaunched.settingsPath);
    await relaunched.api.loadServerUrl(relaunched.win, workspace);
    await tick();
    assert.deepEqual(relaunched.calls.arcaConnects, [picked]);

    // Connecting to the workspace host itself targets the host that was typed.
    await h.ipc.get("omnigent:set-server-url")(setupEvent, workspace);
    await tick();
    assert.deepEqual(h.calls.arcaConnects, [picked, workspace]);
  });

  describe("onboarding connect", () => {
    const setupFrame = (h) => ({ url: `file://${h.api.SETUP_PAGE}` });
    // A setup page that closes after `openChecks` isDestroyed() checks.
    const setupPage = (openChecks = Infinity) => {
      let checks = 0;
      return {
        send() {},
        once() {},
        removeListener() {},
        isDestroyed: () => ++checks > openChecks,
      };
    };
    const saved = (h) =>
      fs.existsSync(h.settingsPath) ? JSON.parse(fs.readFileSync(h.settingsPath, "utf8")) : {};
    function harness(t, options = {}) {
      const h = loadNavigationHarness({
        serverUrl: workspace,
        arcaPath,
        internalFeatures: true,
        ...options,
      });
      t.after(h.cleanup);
      h.api.registerIpc();
      return h;
    }
    const connect = (h, url = workspace, page = setupPage()) =>
      h.ipc.get("omnigent:connect-runner")(
        { sender: page, senderFrame: setupFrame(h) },
        url,
        "remote",
      );
    const failed = { ok: false, errorKind: "timeout", error: "timed out" };

    it("prepares sign-in before connecting to the identical workspace", async (t) => {
      const spog = "https://account.databricks.com/omnigent?o=123";
      let prepared = false;
      const h = harness(t, {
        arcaSetupResult: () => {
          assert.deepEqual(h.calls.arcaConnects, []);
          prepared = true;
          return { ok: true };
        },
        arcaResult: () => {
          assert.equal(prepared, true);
          return { ok: true };
        },
      });
      assert.equal((await connect(h, spog)).ok, true);
      assert.deepEqual(h.calls.arcaSetups, [spog]);
      assert.deepEqual(h.calls.arcaConnects, [spog]);
      assert.equal(saved(h).arca_auto_connect, true);
    });

    it("never prompts from passive auto-connect and never loops after rejected login", async (t) => {
      const h = harness(t, {
        arcaResult: { ok: false, errorKind: "omni-auth", authError: true },
        arcaSetupResult: { ok: false, authError: true, error: "Sign-in canceled" },
      });
      enableFeature(h);
      await h.api.loadServerUrl(h.win, workspace);
      await tick();
      assert.deepEqual(h.calls.arcaSetups, []);
      assert.equal((await connect(h)).error, "Sign-in canceled");
      assert.deepEqual(h.calls.arcaSetups, [workspace]);
      assert.equal(h.calls.arcaConnects.length, 1);
    });

    it("cancels onboarding preparation when setup closes and never starts the connection", async (t) => {
      let finishLogin;
      let loginStarted;
      const started = new Promise((resolve) => {
        loginStarted = resolve;
      });
      const h = harness(t, {
        arcaSetupResult: () =>
          new Promise((resolve) => {
            finishLogin = resolve;
            loginStarted();
          }),
      });
      let closed = false;
      const page = Object.assign(new EventEmitter(), { send() {}, isDestroyed: () => closed });
      const result = connect(h, workspace, page);
      await started;
      assert.ok(finishLogin);
      closed = true;
      page.emit("destroyed");
      assert.equal((await result).canceled, true);
      assert.equal(h.calls.arcaSetupCancels, 1);
      finishLogin({ ok: true });
      assert.equal(h.calls.arcaConnects.length, 0);
      assert.equal(saved(h).arca_auto_connect, undefined);
    });

    it("shares sign-in across setup windows without letting one closure cancel the other", async (t) => {
      let finishLogin;
      const h = harness(t, {
        arcaSetupResult: () =>
          new Promise((resolve) => {
            finishLogin = resolve;
          }),
      });
      let closed = false;
      const page = Object.assign(new EventEmitter(), { send() {}, isDestroyed: () => closed });
      const first = connect(h, workspace, page);
      const second = connect(h);
      await tick();
      assert.deepEqual(h.calls.arcaSetups, [workspace]);
      closed = true;
      page.emit("destroyed");
      assert.equal((await first).canceled, true);
      assert.equal(h.calls.arcaSetupCancels, 0);
      finishLogin({ ok: true });
      assert.equal((await second).ok, true);
      assert.deepEqual(h.calls.arcaConnects, [workspace]);
      assert.equal(h.calls.arcaSetupCancels, 0);
      assert.equal(page.listenerCount("destroyed"), 0);
      assert.equal(saved(h).arca_auto_connect, true);
    });

    it("does not share sign-in or host success across workspace selectors", async (t) => {
      const firstTarget = "https://account.databricks.com/omnigent?o=123";
      const secondTarget = "https://account.databricks.com/omnigent?o=456";
      const authenticated = new Set();
      const finishLogin = new Map();
      const h = harness(t, {
        arcaResult: (url) =>
          authenticated.has(url) ? { ok: true } : { ok: false, errorKind: "omni-auth" },
        arcaSetupResult: (url) =>
          new Promise((resolve) => {
            finishLogin.set(url, resolve);
          }),
      });
      const first = connect(h, firstTarget);
      const second = connect(h, secondTarget);
      await tick();
      assert.deepEqual(h.calls.arcaSetups, [firstTarget, secondTarget]);
      authenticated.add(firstTarget);
      finishLogin.get(firstTarget)({ ok: true });
      assert.equal((await first).ok, true);
      finishLogin.get(secondTarget)({ ok: false, errorKind: "omni-auth", error: "Canceled" });
      assert.equal((await second).ok, false);
      assert.deepEqual(h.calls.arcaConnects, [firstTarget]);
    });

    it("keeps the auto-connect opt-in only when the connect succeeds", async (t) => {
      const ok = harness(t);
      assert.equal((await connect(ok)).ok, true);
      assert.equal(saved(ok).arca_auto_connect, true);
      for (const previous of [undefined, false, true]) {
        const h = harness(t, { arcaResult: failed });
        if (previous !== undefined) {
          fs.writeFileSync(h.settingsPath, JSON.stringify({ arca_auto_connect: previous }));
        }
        // oxlint-disable-next-line no-await-in-loop -- Each case is its own app.
        assert.equal((await connect(h)).ok, false);
        assert.equal(saved(h).arca_auto_connect, previous);
      }
    });

    it("retries a failed run on the next attempt", async (t) => {
      let attempts = 0;
      const h = harness(t, { arcaResult: () => (++attempts === 1 ? failed : { ok: true }) });
      assert.equal((await connect(h)).ok, false);
      assert.equal((await connect(h)).ok, true);
      assert.equal(h.calls.arcaConnects.length, 2);
    });

    it("starts nothing when setup closes while arca is being looked up", async (t) => {
      const h = harness(t);
      // Open at the check after URL resolution, closed at the one after the lookup.
      const result = await connect(h, workspace, setupPage(1));
      assert.equal(result.canceled, true);
      assert.deepEqual(h.calls.arcaSetups, []);
      assert.deepEqual(h.calls.arcaConnects, []);
      assert.equal(saved(h).arca_auto_connect, undefined);
    });

    it("never undoes another window's successful opt-in", async (t) => {
      const other = "https://other.cloud.databricks.com/omnigent";
      const finish = new Map();
      const h = harness(t, {
        arcaResult: (url) =>
          new Promise((resolve) => {
            finish.set(url, resolve);
          }),
      });
      const failing = connect(h, workspace);
      const succeeding = connect(h, other);
      for (let i = 0; i < 100 && finish.size < 2; i++) {
        // oxlint-disable-next-line no-await-in-loop -- Wait for both runs to start.
        await tick();
      }
      finish.get(other)({ ok: true });
      assert.equal((await succeeding).ok, true);
      finish.get(workspace)(failed);
      assert.equal((await failing).ok, false);
      assert.equal(saved(h).arca_auto_connect, true);
    });

    it("restores the preference when overlapping attempts all fail", async (t) => {
      let finishRun;
      const h = harness(t, {
        arcaResult: () =>
          new Promise((resolve) => {
            finishRun = resolve;
          }),
      });
      // Two setup windows connect the same server; they share one run.
      const first = connect(h);
      const second = connect(h);
      for (let i = 0; i < 20; i++) {
        // oxlint-disable-next-line no-await-in-loop -- Let both attempts join the run.
        await tick();
      }
      finishRun(failed);
      assert.equal((await first).ok, false);
      assert.equal((await second).ok, false);
      assert.equal(h.calls.arcaConnects.length, 1);
      assert.equal(saved(h).arca_auto_connect, undefined);
    });

    it("lets a started run finish, and keep the opt-in, after setup closes", async (t) => {
      let finishRun;
      const h = harness(t, {
        arcaResult: () =>
          new Promise((resolve) => {
            finishRun = resolve;
          }),
      });
      let closed = false;
      const page = { send() {}, once() {}, removeListener() {}, isDestroyed: () => closed };
      const attempt = connect(h, workspace, page);
      for (let i = 0; i < 100 && h.calls.arcaConnects.length === 0; i++) {
        // oxlint-disable-next-line no-await-in-loop -- Wait for the run to start.
        await tick();
      }
      closed = true;
      finishRun({ ok: true });
      const result = await attempt;
      assert.equal(result.ok, true);
      assert.equal(result.canceled, undefined);
      assert.equal(saved(h).arca_auto_connect, true);
    });

    it("keeps the manual connect on Databricks servers, even through a hand-edited label", async (t) => {
      const h = harness(t);
      fs.writeFileSync(
        h.settingsPath,
        JSON.stringify({
          arca_auto_connect: true,
          server_labels: { [new URL(workspace).origin]: "https://evil.example/" },
        }),
      );
      await h.api.loadServerUrl(h.win, workspace);
      await tick();
      const result = await h.ipc.get("omnigent:arca-connect")({
        sender: h.webContents,
        senderFrame: { url: workspace },
      });
      assert.match(result.error, /Databricks-managed servers/);
      assert.deepEqual(h.calls.arcaConnects, []);
    });
  });

  it("stays off without the feature flag, even with arca installed", async (t) => {
    const h = loadNavigationHarness({ serverUrl: workspace, databricksMode: "browser", arcaPath });
    t.after(h.cleanup);
    await h.api.loadServerUrl(h.win, workspace);
    await tick();
    assert.deepEqual(h.calls.arcaConnects, []);
  });

  it("turns on with OMNIGENT_ARCA_AUTO_CONNECT=1", async (t) => {
    process.env.OMNIGENT_ARCA_AUTO_CONNECT = "1";
    let h;
    try {
      h = loadNavigationHarness({ serverUrl: workspace, databricksMode: "browser", arcaPath });
    } finally {
      delete process.env.OMNIGENT_ARCA_AUTO_CONNECT;
    }
    t.after(h.cleanup);
    await h.api.loadServerUrl(h.win, workspace);
    await tick();
    assert.deepEqual(h.calls.arcaConnects, [workspace]);
  });

  it("doesn't try without an installed arca CLI", async (t) => {
    const h = loadNavigationHarness({ serverUrl: workspace, databricksMode: "browser" });
    t.after(h.cleanup);
    enableFeature(h);
    await h.api.loadServerUrl(h.win, workspace);
    await tick();
    assert.deepEqual(h.calls.arcaConnects, []);
  });

  it("skips servers that aren't managed", async (t) => {
    const local = "http://localhost:6767";
    const h = loadNavigationHarness({ serverUrl: local, arcaPath });
    t.after(h.cleanup);
    enableFeature(h);
    await h.api.loadServerUrl(h.win, local);
    await tick();
    assert.deepEqual(h.calls.arcaConnects, []);
  });
});

describe("Databricks auth mode wiring", () => {
  const workspace = "https://workspace.cloud.databricks.com/omnigent";
  const databricksApp = "https://demo-123.apps.example.test/";

  it("connects a pasted HTTP workspace URL using HTTPS auth and the Omnigent mount", async (t) => {
    const target = "https://workspace.cloud.databricks.com/omnigent?o=123";
    const originalFetch = globalThis.fetch;
    globalThis.fetch = async () => ({ headers: new Headers({ server: "databricks" }) });
    t.after(() => {
      globalThis.fetch = originalFetch;
    });
    const h = loadNavigationHarness({
      serverUrl: target,
      databricksMode: "browser",
      normalizeServer: urlHelpers.normalizeUrl,
      expandWorkspace: urlHelpers.expandDatabricksWorkspaceUrl,
    });
    t.after(h.cleanup);
    h.api.registerIpc();
    await h.ipc.get("omnigent:set-server-url")(
      { sender: h.webContents, senderFrame: { url: `file://${h.api.SETUP_PAGE}` } },
      "http://workspace.cloud.databricks.com/omnigent?o=123",
    );
    assert.deepEqual(h.calls.loadURL, [[target]]);
    assert.equal(h.calls.auth.length, 1);
    assert.equal(h.calls.auth[0][1], "https://workspace.cloud.databricks.com");
    assert.equal(h.api.windows.get(h.win).origin, "https://workspace.cloud.databricks.com");
    const saved = JSON.parse(fs.readFileSync(h.settingsPath, "utf8"));
    assert.equal(saved.server_url, target);
    assert.deepEqual(saved.recent_servers, [target]);
  });
  const tick = () =>
    new Promise((resolve) => {
      setTimeout(resolve, 5);
    });

  it("prepares browser auth before an explicit connection loads", async (t) => {
    const h = loadNavigationHarness({ serverUrl: workspace, databricksMode: "browser" });
    t.after(h.cleanup);
    await h.api.loadServerUrl(h.win, workspace, undefined, { interactive: true });
    assert.equal(h.calls.auth.length, 1);
    assert.equal(h.calls.auth[0][2].interactive, true);
    assert.deepEqual(h.calls.loadURL, [[workspace]]);
    assert.deepEqual(h.calls.manifests, [workspace]);
  });

  it("fails into shell-owned retry, never embedded login, when OAuth is unavailable", async (t) => {
    const h = loadNavigationHarness({
      serverUrl: workspace,
      databricksMode: "browser",
      ensureSession: async () => {
        throw new Error("OAuth client unavailable");
      },
    });
    t.after(h.cleanup);
    await assert.rejects(
      h.api.loadServerUrl(h.win, workspace, undefined, { interactive: true }),
      /unavailable/,
    );
    await tick();
    assert.deepEqual(h.calls.loadURL, []);
    assert.equal(h.api.windows.get(h.win).origin, null);
    const params = new URLSearchParams(h.calls.loadFile[0][1].search);
    assert.equal(params.get("error"), "Couldn't sign in to Databricks. Please try again.");
    assert.equal(params.get("url"), workspace);
  });

  it("signs in through the browser on the next Connect after a rejected session", async (t) => {
    let rejected = false;
    const h = loadNavigationHarness({
      serverUrl: workspace,
      databricksMode: "browser",
      ensureSession: async (_ses, origin) => {
        if (rejected) return origin;
        rejected = true;
        throw Object.assign(new Error("rejected"), { errorCode: "SESSION_REJECTED" });
      },
    });
    t.after(h.cleanup);
    const connect = () => h.api.loadServerUrl(h.win, workspace, undefined, { interactive: true });
    await assert.rejects(connect(), /rejected/);
    await connect();
    await connect();
    assert.deepEqual(
      h.calls.auth.map((call) => call[2].useStoredCredentials),
      [true, false, true],
    );
  });

  it("signs in through the browser from an account URL whose workspace rejected its session", async (t) => {
    const accountPick = "https://spog.cloud.databricks.com/?o=123";
    let rejected = false;
    const h = loadNavigationHarness({
      serverUrl: workspace,
      databricksMode: "browser",
      ensureSession: async (_ses, origin, { storedOrigin = origin } = {}) => {
        if (rejected) return storedOrigin;
        rejected = true;
        throw Object.assign(new Error("rejected"), { errorCode: "SESSION_REJECTED" });
      },
    });
    t.after(h.cleanup);
    const workspaceOrigin = new URL(workspace).origin;
    fs.writeFileSync(
      h.settingsPath,
      JSON.stringify({ server_labels: { [workspaceOrigin]: accountPick } }),
    );
    await assert.rejects(h.api.loadServerUrl(h.win, workspace), /rejected/);
    const connect = () => h.api.loadServerUrl(h.win, accountPick, undefined, { interactive: true });
    await connect();
    await connect();
    assert.deepEqual(
      h.calls.auth.slice(1).map((call) => [call[2].storedOrigin, call[2].useStoredCredentials]),
      [
        [workspaceOrigin, false],
        [workspaceOrigin, true],
      ],
    );
  });

  it("signs a workspace out from the server picker, in every window on it", async (t) => {
    const h = loadNavigationHarness({ serverUrl: workspace, databricksMode: "browser" });
    t.after(h.cleanup);
    h.api.registerIpc();
    await h.api.loadServerUrl(h.win, workspace, undefined, { interactive: true });
    h.setUrl(workspace);
    const pageEvent = { sender: h.webContents, senderFrame: { url: workspace } };
    const picker = await h.ipc.get("omnigent:get-server-picker")(pageEvent);
    assert.equal(picker.canSignOut, true);

    // A second window on the same workspace is signed out with it.
    const otherLoads = [];
    const other = {
      isDestroyed: () => false,
      webContents: {
        on: () => {},
        removeListener: () => {},
        stop: () => {},
        getURL: () => workspace,
      },
      loadFile: (...args) => {
        otherLoads.push(args);
        return Promise.resolve();
      },
    };
    h.api.windows.set(other, {
      origin: new URL(workspace).origin,
      serverUrl: workspace,
      ephemeral: false,
      badgeCount: 0,
      browserRegistry: { closeAll: () => {} },
    });

    assert.equal(await h.ipc.get("omnigent:sign-out-of-server")(pageEvent), true);
    await tick();
    const origin = new URL(workspace).origin;
    assert.deepEqual(h.calls.forgottenTokens, [origin]);
    assert.equal(h.api.windows.get(other).origin, null);
    assert.equal(new URLSearchParams(otherLoads.at(-1)[1].search).get("error"), null);
    assert.ok(h.calls.cookiesRemoved.some(([, name]) => name === "DBAUTH"));
    assert.equal(h.api.windows.get(h.win).origin, null);
    const params = new URLSearchParams(h.calls.loadFile.at(-1)[1].search);
    assert.equal(params.get("error"), null);
    assert.equal(params.get("url"), workspace);
  });

  it("offers Server → Sign Out of Server whatever web app the server runs", async (t) => {
    const h = loadNavigationHarness({ serverUrl: workspace, databricksMode: "browser" });
    t.after(h.cleanup);
    h.electron.BrowserWindow.getFocusedWindow = () => h.win;
    h.api.buildMenu();
    const item = h.calls.appMenu.getMenuItemById("sign_out_server");
    assert.equal(item.label, "Sign Out of Server");
    await h.api.loadServerUrl(h.win, workspace, undefined, { interactive: true });
    assert.equal(item.enabled, true);
    item.click();
    await tick();
    assert.deepEqual(h.calls.forgottenTokens, [new URL(workspace).origin]);
    assert.equal(new URLSearchParams(h.calls.loadFile.at(-1)[1].search).get("error"), null);
    // Back on the setup page, there's nothing to sign out of.
    assert.equal(item.enabled, false);
  });

  it("keeps the menu item disabled for a server whose sign-in isn't the shell's", async (t) => {
    const h = loadNavigationHarness({ serverUrl: "https://plain.example" });
    t.after(h.cleanup);
    h.electron.BrowserWindow.getFocusedWindow = () => h.win;
    h.api.buildMenu();
    await h.api.loadServerUrl(h.win, "https://plain.example");
    assert.equal(h.calls.appMenu.getMenuItemById("sign_out_server").enabled, false);
  });

  it("waits for a renewal already running before clearing the sign-in", async (t) => {
    let release;
    const h = loadNavigationHarness({
      serverUrl: workspace,
      databricksMode: "browser",
      ensureSession: async (_ses, origin, opts) => {
        if (opts?.interactive === false) {
          await new Promise((resolve) => {
            release = resolve;
          });
        }
        return origin;
      },
    });
    t.after(h.cleanup);
    h.api.registerIpc();
    await h.api.loadServerUrl(h.win, workspace, undefined, { interactive: true });
    h.setUrl(workspace);
    // The cookie disappears, so a background renewal starts and stays pending.
    h.electron.session.defaultSession.cookies.emit(
      "changed",
      {},
      { name: "DBAUTH", domain: new URL(workspace).hostname, hostOnly: true },
      "explicit",
      true,
    );
    await tick();
    assert.equal(typeof release, "function", "no renewal started");
    const pageEvent = { sender: h.webContents, senderFrame: { url: workspace } };
    const signingOut = h.ipc.get("omnigent:sign-out-of-server")(pageEvent);
    await tick();
    assert.equal(h.calls.forgottenTokens, undefined, "cleared before the renewal settled");
    release();
    assert.equal(await signingOut, true);
    assert.deepEqual(h.calls.forgottenTokens, [new URL(workspace).origin]);
  });

  it("holds a connection that starts during sign-out until the credentials are gone", async (t) => {
    const order = [];
    let release;
    const h = loadNavigationHarness({
      serverUrl: workspace,
      databricksMode: "browser",
      deleteStoredToken: () => order.push("forgot"),
      ensureSession: async (_ses, origin, opts) => {
        order.push(`session(interactive=${opts?.interactive})`);
        if (opts?.interactive === false && !release) {
          await new Promise((resolve) => {
            release = resolve;
          });
        }
        return origin;
      },
    });
    t.after(h.cleanup);
    h.api.registerIpc();
    await h.api.loadServerUrl(h.win, workspace, undefined, { interactive: true });
    h.setUrl(workspace);
    h.electron.session.defaultSession.cookies.emit(
      "changed",
      {},
      { name: "DBAUTH", domain: new URL(workspace).hostname, hostOnly: true },
      "explicit",
      true,
    );
    await tick();
    const pageEvent = { sender: h.webContents, senderFrame: { url: workspace } };
    const signingOut = h.ipc.get("omnigent:sign-out-of-server")(pageEvent);
    await tick();
    // A reconnect or New Window to the same workspace while sign-out waits.
    const reconnecting = h.api.loadServerUrl(h.win, workspace).catch(() => {});
    await tick();
    release();
    assert.equal(await signingOut, true);
    await reconnecting;
    // The reconnect never read the old credentials: it waited, and sign-out
    // then sent its window to the connect screen.
    assert.deepEqual(order, ["session(interactive=true)", "session(interactive=false)", "forgot"]);
    assert.equal(h.api.windows.get(h.win).origin, null);
  });

  it("signs out a window that is reconnecting to the workspace too", async (t) => {
    const offlineError = () => new TypeError("fetch failed");
    let failing = false;
    const h = loadNavigationHarness({
      serverUrl: workspace,
      databricksMode: "browser",
      ensureSession: async (_ses, origin) => {
        if (failing) throw offlineError();
        return origin;
      },
    });
    t.after(h.cleanup);
    h.api.setReconnectDelaysMs([60_000]);
    // This window goes offline and waits behind the reconnect overlay, unpinned.
    failing = true;
    await assert.rejects(h.api.loadServerUrl(h.win, workspace));
    assert.equal(h.api.windows.get(h.win).origin, null);
    assert.ok(h.overlay.hint, "the window should be reconnecting");
    // Another window on the same workspace signs out.
    const other = {
      isDestroyed: () => false,
      webContents: {
        on: () => {},
        removeListener: () => {},
        stop: () => {},
        getURL: () => workspace,
      },
      loadFile: () => Promise.resolve(),
    };
    h.api.windows.set(other, {
      origin: new URL(workspace).origin,
      serverUrl: workspace,
      ephemeral: false,
      badgeCount: 0,
      browserRegistry: { closeAll: () => {} },
    });
    failing = false;
    assert.equal(await h.api.signOutOfServer(other), true);
    await tick();
    assert.equal(h.overlay.hint, null, "the reconnect was cancelled");
    const params = new URLSearchParams(h.calls.loadFile.at(-1)[1].search);
    assert.equal(params.get("error"), null);
  });

  it("clears the cookie and says so when forgetting the token fails", async (t) => {
    const h = loadNavigationHarness({
      serverUrl: workspace,
      databricksMode: "browser",
      deleteStoredToken: () => {
        throw new Error("disk full");
      },
    });
    t.after(h.cleanup);
    h.api.registerIpc();
    await h.api.loadServerUrl(h.win, workspace, undefined, { interactive: true });
    h.setUrl(workspace);
    const pageEvent = { sender: h.webContents, senderFrame: { url: workspace } };
    assert.equal(await h.ipc.get("omnigent:sign-out-of-server")(pageEvent), false);
    await tick();
    assert.ok(h.calls.cookiesRemoved.some(([, name]) => name === "DBAUTH"));
    const params = new URLSearchParams(h.calls.loadFile.at(-1)[1].search);
    assert.match(params.get("error"), /^Couldn't finish signing out of /);
    // The next Connect still goes to the browser, so another account can sign in.
    await h.api.loadServerUrl(h.win, workspace, undefined, { interactive: true });
    assert.equal(h.calls.auth.at(-1)[2].useStoredCredentials, false);
  });

  it("only lets the connected server page ask to sign out", async (t) => {
    const h = loadNavigationHarness({ serverUrl: workspace, databricksMode: "browser" });
    t.after(h.cleanup);
    h.api.registerIpc();
    h.setUrl("https://evil.example/");
    await assert.rejects(
      h.ipc.get("omnigent:sign-out-of-server")({
        sender: h.webContents,
        senderFrame: { url: "https://evil.example/" },
      }),
      /only available to a connected server page/,
    );
    assert.equal(h.calls.forgottenTokens, undefined);
  });

  it("keeps requiring browser sign-in after a cancelled one", async (t) => {
    const outcomes = [
      Object.assign(new Error("rejected"), { errorCode: "SESSION_REJECTED" }),
      Object.assign(new Error("cancelled"), { name: "AbortError" }),
    ];
    const h = loadNavigationHarness({
      serverUrl: workspace,
      databricksMode: "browser",
      ensureSession: async (_ses, origin) => {
        const outcome = outcomes.shift();
        if (outcome) throw outcome;
        return origin;
      },
    });
    t.after(h.cleanup);
    const connect = () => h.api.loadServerUrl(h.win, workspace, undefined, { interactive: true });
    await assert.rejects(connect(), /rejected/);
    await assert.rejects(connect(), /cancelled/);
    await connect();
    await connect();
    assert.deepEqual(
      h.calls.auth.map((call) => call[2].useStoredCredentials),
      [true, false, false, true],
    );
  });

  const offline = () => new TypeError("fetch failed");
  const ipAclBlocked = () => Object.assign(new Error("HTTP 403"), { errorCode: "IP_ACL_BLOCKED" });
  const serverError = () => Object.assign(new Error("HTTP 503"), { status: 503 });
  const [couldnt, blocked] = ["Couldn't reach Databricks.", "Databricks blocked this network."];
  const vpn = "Check that you're connected to the VPN";
  const network = "Check your network connection";
  const allowed = "Connect from a network the workspace allows";
  const thenConnect = (message) => `${message}, then click Connect.`;
  const signIn = "Couldn't sign in to Databricks. Please try again.";
  const unavailable = "Databricks isn't responding.";
  // [managed device, renewal failure (null: unreachable page load), overlay hint, final message]
  for (const [internalFeatures, failure, hint, final] of [
    [true, offline, `${vpn}.`, thenConnect(`${couldnt} ${vpn}`)],
    [false, offline, `${network}.`, thenConnect(`${couldnt} ${network}`)],
    [true, ipAclBlocked, `${blocked} ${vpn}.`, thenConnect(`${blocked} ${vpn}`)],
    [false, ipAclBlocked, `${blocked} ${allowed}.`, thenConnect(`${blocked} ${allowed}`)],
    [true, null, `${vpn}.`, thenConnect(`${couldnt} ${vpn}`)],
    [false, null, `${network}.`, thenConnect(`${couldnt} ${network}`)],
    // The server answered, so there's no network or VPN advice.
    [true, serverError, unavailable, signIn],
  ]) {
    it(`shows "${hint}" over the page while retrying, then "${final}"`, async (t) => {
      const finals = [];
      // [40]: retrying, then Cancel; []: the fast retries ran out.
      for (const retries of [[40], []]) {
        const h = loadNavigationHarness({
          serverUrl: workspace,
          databricksMode: "browser",
          internalFeatures,
          ensureSession: async () => {
            throw failure();
          },
        });
        t.after(h.cleanup);
        h.api.setReconnectDelaysMs(retries);
        // Show the blocked-network hint right away so its wording can be asserted.
        h.api.setBlockedHintDelayMs(0);
        if (failure) {
          // oxlint-disable-next-line no-await-in-loop
          await assert.rejects(h.api.loadServerUrl(h.win, workspace));
        } else h.emit("did-fail-load", -105, "ERR", `${workspace}/c/1`, true);
        // oxlint-disable-next-line no-await-in-loop
        await wait();
        // Network failures keep retrying past the fast retries; only Cancel stops them.
        if (retries.length || failure !== serverError) {
          // The page stays underneath the overlay.
          assert.equal(h.overlay.hint, hint);
          assert.deepEqual(h.calls.loadFile, []);
          const attempts = h.calls.auth.length;
          h.overlay.cancel();
          // oxlint-disable-next-line no-await-in-loop
          await wait(60);
          assert.equal(h.calls.auth.length, attempts, "Cancel stops the pending reconnect");
        }
        assert.equal(h.overlay.hint, null);
        const params = new URL(h.webContents.getURL()).searchParams;
        // The setup page keeps the mounted server URL for the next Connect.
        finals.push([params.get("error"), params.get("url")]);
      }
      assert.deepEqual(finals, [
        [final, workspace],
        [final, workspace],
      ]);
    });
  }

  it("prepares stored credentials on saved-server launch and deep-link loads", async (t) => {
    const h = loadNavigationHarness({
      savedServerUrl: workspace,
      serverUrl: workspace,
      databricksMode: "browser",
    });
    t.after(h.cleanup);
    h.api.createWindow();
    await tick();
    assert.equal(h.calls.auth[0][2].interactive, false);
    assert.deepEqual(h.calls.loadURL, [[workspace]]);
    await h.api.loadServerUrl(h.win, workspace, "/c/deep-linked");
    assert.equal(h.calls.auth[1][2].interactive, false);
    assert.deepEqual(h.calls.loadURL[1], [`${workspace}/c/deep-linked`]);
  });

  for (const v2 of [false, true]) {
    it(`opens a clean selector without stored credentials, then signs in on Connect (v2=${v2})`, async (t) => {
      const origin = new URL(workspace).origin;
      const workspaceNetwork = createWorkspaceNetwork(origin, {
        oauth: {
          getValidStoredToken: async () => {
            throw Object.assign(new Error("no stored token"), { errorCode: "NO_STORED_TOKEN" });
          },
          runInteractiveLogin: async () => {
            workspaceNetwork.browserSignIns++;
            return { tokens: { access_token: "token" }, issuerOrigin: origin };
          },
        },
      });
      const h = loadNavigationHarness({
        isPackaged: true,
        env: { OMNIGENT_SERVER_SELECTOR_V2: v2 ? "1" : "0" },
        savedServerUrl: workspace,
        serverUrl: workspace,
        managedServers: v2 ? [workspace] : [],
        databricksMode: "browser",
        network: workspaceNetwork,
      });
      t.after(h.cleanup);
      h.api.registerIpc();
      h.api.createWindow();
      await until(() => h.calls.loadFile.length === 1, "the server selector");
      const [page, options] = h.calls.loadFile[0];
      const params = new URLSearchParams(options.search);
      assert.equal(path.basename(page), v2 ? "server-selector-v2.html" : "index.html");
      assert.equal(params.get("error"), null);
      assert.equal(params.get("url"), workspace);
      assert.equal(params.get("step"), "server");
      assert.equal(h.api.windows.get(h.win).origin, null);
      assert.deepEqual(h.calls.loadURL, []);
      assert.equal(workspaceNetwork.sessionCreates, 0);
      assert.equal(workspaceNetwork.browserSignIns, 0);

      await h.ipc.get("omnigent:set-server-url")(
        { sender: h.webContents, senderFrame: { url: h.webContents.getURL() } },
        workspace,
      );
      assert.equal(workspaceNetwork.browserSignIns, 1);
      assert.equal(workspaceNetwork.sessionCreates, 1);
      assert.deepEqual(h.calls.loadURL, [[workspace]]);
      assert.equal(h.api.windows.get(h.win).origin, origin);
    });
  }

  it("upgrades a saved HTTP workspace before restoring authentication", async (t) => {
    const target = "https://workspace.cloud.databricks.com/omnigent?o=123";
    const h = loadNavigationHarness({
      savedServerUrl: target.replace("https:", "http:"),
      serverUrl: target,
      databricksMode: "browser",
    });
    t.after(h.cleanup);
    h.api.createWindow();
    await tick();
    assert.deepEqual(h.calls.loadURL, [[target]]);
    assert.equal(h.calls.auth.length, 1);
    assert.equal(h.calls.auth[0][1], "https://workspace.cloud.databricks.com");
  });

  it("never opens browser OAuth for the explicit embedded rollback or non-Databricks servers", async (t) => {
    await Promise.all(
      [
        [workspace, "embedded"],
        [databricksApp, "embedded"],
        ["https://server.example", "browser"],
      ].map(async ([url, mode]) => {
        const h = loadNavigationHarness({
          serverUrl: url,
          databricksMode: mode,
          isDatabricksApp: isExampleApp,
        });
        t.after(h.cleanup);
        await h.api.loadServerUrl(h.win, url, undefined, { interactive: true });
        assert.deepEqual(h.calls.auth, []);
        assert.deepEqual(h.calls.appSignIns, []);
        assert.deepEqual(h.calls.appStoredTokens, []);
        assert.deepEqual(h.calls.loadURL, [[url]]);
        assert.equal(h.webRequest.beforeRequest, undefined);
      }),
    );
  });

  it("signs in to a Databricks App through its workspace in the system browser", async (t) => {
    const app = new URL(databricksApp).origin;
    const h = loadNavigationHarness({
      serverUrl: databricksApp,
      databricksMode: "browser",
      isDatabricksApp: isExampleApp,
    });
    t.after(h.cleanup);
    await h.api.loadServerUrl(h.win, databricksApp, undefined, { interactive: true });
    assert.deepEqual(h.calls.auth, [], "an App has no DBAUTH session to mint");
    assert.deepEqual(h.calls.appStoredTokens, [app]);
    assert.deepEqual(h.calls.appSignIns, [APP_WORKSPACE_ORIGIN]);
    assert.deepEqual(h.calls.loadURL, [[databricksApp]]);

    h.api.registerLocalhostAccess();
    const hook = h.calls.localhostCors[3];
    const request = (url, extra = {}) =>
      hook({
        url,
        webContentsId: h.webContents.id,
        initiatorOrigin: app,
        requestHeaders: { Accept: "*/*" },
        ...extra,
      });
    const signedIn = { Accept: "*/*", Authorization: "Bearer app-token" };
    assert.deepEqual(request(`${app}/v1/sessions`), signedIn);
    assert.deepEqual(request(`${app.replace("https:", "wss:")}/v1/stream`), signedIn);
    assert.equal(request(`${app}/v1/sessions`, { webContentsId: 99 }), null);

    assert.equal(await h.api.signOutOfServer(h.win), true);
    assert.deepEqual(h.calls.forgottenTokens, [app]);
    assert.equal(request(`${app}/v1/sessions`), null, "signing out drops the App's credential");
  });

  it("adds a developer's custom headers to an App's requests without replacing its credential", async (t) => {
    const app = new URL(databricksApp).origin;
    const h = loadNavigationHarness({
      serverUrl: databricksApp,
      databricksMode: "browser",
      isDatabricksApp: isExampleApp,
    });
    t.after(h.cleanup);
    await h.api.loadServerUrl(h.win, databricksApp, undefined, { interactive: true });
    fs.writeFileSync(
      h.settingsPath,
      JSON.stringify({
        custom_request_headers: [{ name: "X-Route-Selector", value: "instance-7" }],
      }),
    );
    h.api.registerLocalhostAccess();
    const hook = h.calls.localhostCors[3];
    assert.equal(h.calls.localhostCors[4], undefined, "developer mode sees every request");
    assert.deepEqual(
      hook({
        url: `${app}/v1/sessions`,
        webContentsId: h.webContents.id,
        initiatorOrigin: app,
        requestHeaders: {},
      }),
      { Authorization: "Bearer app-token", "X-Route-Selector": "instance-7" },
    );
  });

  function restoredApp() {
    let token = "stored";
    const h = loadNavigationHarness({
      serverUrl: databricksApp,
      databricksMode: "browser",
      isDatabricksApp: isExampleApp,
      databricksApp: {
        storedToken: async (_origin, { forceRefresh }) => {
          if (forceRefresh) token = "refreshed";
          return token;
        },
        loadToken: () => ({
          access_token: token,
          expires_at: Math.floor(Date.now() / 1000) + 3600,
          workspace: APP_WORKSPACE_ORIGIN,
        }),
      },
    });
    const bearer = () => {
      h.api.registerLocalhostAccess();
      const app = new URL(databricksApp).origin;
      const hook = h.calls.localhostCors[3];
      const details = { url: `${app}/v1/sessions`, initiatorOrigin: app, requestHeaders: {} };
      return hook({ ...details, webContentsId: h.webContents.id })?.Authorization;
    };
    return { h, bearer };
  }

  it("refreshes an App's token instead of following its workspace sign-in redirect", async (t) => {
    const { h, bearer } = restoredApp();
    t.after(h.cleanup);
    await h.api.loadServerUrl(h.win, databricksApp);
    assert.deepEqual(h.calls.appSignIns, [], "a restore never opens the browser");
    assert.equal(bearer(), "Bearer stored");
    const cancelled = [];
    h.webRequest.beforeRequest(
      {
        url: `${APP_WORKSPACE_ORIGIN}/oidc/oauth2/v2.0/authorize?client_id=app`,
        resourceType: "mainFrame",
        webContentsId: h.webContents.id,
      },
      (response) => cancelled.push(response.cancel === true),
    );
    await until(() => h.calls.loadURL.length === 2, "the renewed reload");
    assert.deepEqual(cancelled, [true]);
    assert.equal(bearer(), "Bearer refreshed");
    assert.deepEqual(h.calls.loadURL[1], [databricksApp]);
    assert.equal(h.api.windows.get(h.win).origin, new URL(databricksApp).origin);
  });

  it("refreshes an App's token instead of opening its workspace sign-in in a popup", async (t) => {
    const { h, bearer } = restoredApp();
    t.after(h.cleanup);
    h.api.createWindow(databricksApp);
    await until(() => h.calls.loadURL.length === 1, "the App load");
    const signInUrl = `${APP_WORKSPACE_ORIGIN}/oidc/oauth2/v2.0/authorize?client_id=app`;
    const opened = h.windowOpen({ url: signInUrl, disposition: "new-window", features: "" });
    assert.equal(opened.action, "deny");
    await until(() => h.calls.loadURL.length === 2, "the renewed reload");
    assert.equal(bearer(), "Bearer refreshed");
  });

  it("excludes browser mode from legacy expiry reloads and the away banner", async (t) => {
    const h = loadNavigationHarness({ serverUrl: workspace, databricksMode: "browser" });
    t.after(h.cleanup);
    h.api.setAwayBannerDelayMs(1);
    h.api.createWindow(workspace);
    await tick();
    h.api.registerSessionExpiryAccess();
    h.webRequest.beforeRedirect({
      url: `${new URL(workspace).origin}/api/test`,
      statusCode: 303,
      redirectURL: `${new URL(workspace).origin}/login.html`,
    });
    h.setUrl("https://identity.example/login");
    h.emit("did-navigate", "https://identity.example/login");
    await tick();
    assert.equal(h.calls.reloads, 0);
    assert.equal(h.calls.auth.length, 1);
    assert.deepEqual(h.bannerCalls.show, []);
  });

  it("keeps late login navigation blocked after failed renewal unpins the window", async (t) => {
    let first = true;
    const h = loadNavigationHarness({
      serverUrl: workspace,
      databricksMode: "browser",
      ensureSession: async (_ses, origin) => {
        if (first) {
          first = false;
          return origin;
        }
        throw Object.assign(new Error("stored token is expired with no refresh token"), {
          errorCode: "NO_REFRESH_TOKEN",
        });
      },
    });
    t.after(h.cleanup);
    await h.api.loadServerUrl(h.win, workspace);
    const session = h.calls.auth[0][0];
    session.cookies.emit(
      "changed",
      {},
      {
        name: "DBAUTH",
        domain: new URL(workspace).hostname,
        hostOnly: true,
      },
      "expired",
      true,
    );
    await tick();
    assert.equal(h.api.windows.get(h.win).origin, null);
    assert.equal(h.calls.loadFile.length, 1);
    const params = new URLSearchParams(h.calls.loadFile[0][1].search);
    assert.equal(params.get("url"), workspace);
    assert.equal(params.get("error"), "Session expired. Connect to sign in again.");
    const request = (url) => {
      let result;
      h.webRequest.beforeRequest(
        { webContentsId: h.webContents.id, resourceType: "mainFrame", url },
        (reply) => {
          result = reply;
        },
      );
      return result;
    };
    assert.equal(request(`${new URL(workspace).origin}/login/sso`).cancel, true);
    assert.equal(request("https://identity.example/login").cancel, true);
    assert.notEqual(request(`file://${h.api.SETUP_PAGE}?error=expired`).cancel, true);
    await h.api.loadServerUrl(h.win, "https://server.example");
    assert.notEqual(request("https://server.example").cancel, true);
    first = true;
    await h.api.loadServerUrl(h.win, workspace, undefined, { interactive: true });
    assert.notEqual(request(workspace).cancel, true);
  });

  it("returns to the selector when a same-document navigation enters workspace login", async (t) => {
    const h = loadNavigationHarness({ serverUrl: workspace, databricksMode: "browser" });
    t.after(h.cleanup);
    await h.api.loadServerUrl(h.win, workspace);
    h.emit("did-navigate-in-page", `${new URL(workspace).origin}/login/sso`, true);
    await tick();
    assert.equal(h.api.windows.get(h.win).origin, null);
    assert.equal(h.calls.loadFile.length, 1);
    assert.equal(h.calls.auth.length, 1);
  });

  it("retains legacy expiry reloads with the explicit embedded rollback", (t) => {
    const h = loadNavigationHarness({ serverUrl: workspace, databricksMode: "embedded" });
    t.after(h.cleanup);
    h.api.registerSessionExpiryAccess();
    h.webRequest.beforeRedirect({
      url: `${workspace}/api/test`,
      statusCode: 303,
      redirectURL: `${new URL(workspace).origin}/login.html`,
    });
    assert.equal(h.calls.reloads, 1);
    assert.deepEqual(h.calls.auth, []);
  });

  it("routes setup and server-switch IPC through the selected authentication mode", async (t) => {
    const h = loadNavigationHarness({ serverUrl: workspace, databricksMode: "browser" });
    t.after(h.cleanup);
    h.api.registerIpc();
    const setupEvent = {
      sender: h.webContents,
      senderFrame: { url: `file://${h.api.SETUP_PAGE}` },
    };
    await h.ipc.get("omnigent:set-server-url")(setupEvent, workspace);
    assert.equal(h.calls.auth.length, 1);
    assert.equal(h.calls.auth[0][2].interactive, true);
    fs.writeFileSync(h.settingsPath, JSON.stringify({ recent_servers: [workspace] }));
    h.setUrl(workspace);
    await h.ipc.get("omnigent:switch-server")(
      { sender: h.webContents, senderFrame: { url: workspace } },
      workspace,
    );
    await tick();
    assert.equal(h.calls.auth.length, 2);
    assert.equal(h.calls.auth[1][2].interactive, false);
  });

  describe("server labels", () => {
    const picked = "https://accounts.cloud.databricks.com/omnigent?o=123";
    const pickedListed = "https://accounts.cloud.databricks.com/?o=123";
    const workspaceOrigin = new URL(workspace).origin;
    const setupEvent = (h) => ({
      sender: h.webContents,
      senderFrame: { url: `file://${h.api.SETUP_PAGE}` },
    });
    const pageEvent = (h) => ({ sender: h.webContents, senderFrame: { url: workspace } });
    const saved = (h) => JSON.parse(fs.readFileSync(h.settingsPath, "utf8"));
    // main.js runs in its own VM context: compare its values structurally.
    const plain = (value) => JSON.parse(JSON.stringify(value));

    // Sign-in at an account-level URL lands on the workspace's own host.
    async function joinThroughAccount(t, options = {}) {
      const h = loadNavigationHarness({
        serverUrl: picked,
        databricksMode: "browser",
        ensureSession: async () => workspaceOrigin,
        ...options,
      });
      t.after(h.cleanup);
      h.api.registerIpc();
      await h.ipc.get("omnigent:set-server-url")(setupEvent(h), picked);
      h.setUrl(workspace);
      return h;
    }

    it("keeps the workspace URL for sign-in, and shows the pick", async (t) => {
      const h = await joinThroughAccount(t);
      assert.equal(saved(h).server_url, workspace);
      assert.deepEqual(saved(h).recent_servers, [workspace]);
      assert.deepEqual(saved(h).server_labels, { [workspaceOrigin]: picked });
      assert.deepEqual(plain(await h.ipc.get("omnigent:get-recent-servers")(setupEvent(h))), [
        pickedListed,
      ]);
      assert.equal(await h.ipc.get("omnigent:get-server-url")(setupEvent(h)), picked);
      const picker = plain(await h.ipc.get("omnigent:get-server-picker")(pageEvent(h)));
      assert.equal(picker.currentOrigin, workspaceOrigin);
      assert.equal(picker.currentServer, picked);
      assert.deepEqual(picker.recentServers, [workspace]);
      assert.deepEqual(picker.recentLabels, { [workspace]: picked });
    });

    it("folds the workspace into the organization's server on the setup page", async (t) => {
      const h = await joinThroughAccount(t, { managedServers: [picked] });
      assert.deepEqual(plain(await h.ipc.get("omnigent:get-recent-servers")(setupEvent(h))), []);
    });

    it("lists the workspace once when the organization provides the workspace URL itself", async (t) => {
      const h = await joinThroughAccount(t, { managedServers: [`${workspaceOrigin}/`] });
      assert.deepEqual(plain(await h.ipc.get("omnigent:get-recent-servers")(setupEvent(h))), []);
    });

    it("forgets without adding labels to settings that had none", async (t) => {
      const h = loadNavigationHarness();
      t.after(h.cleanup);
      h.api.registerIpc();
      fs.writeFileSync(
        h.settingsPath,
        JSON.stringify({ recent_servers: ["https://a.example.com/", "https://b.example.com/"] }),
      );
      await h.ipc.get("omnigent:forget-recent-server")(setupEvent(h), "https://a.example.com/");
      assert.deepEqual(saved(h), { recent_servers: ["https://b.example.com/"] });
    });

    it("keeps the workspace listed next to another workspace on the same account host", async (t) => {
      const h = await joinThroughAccount(t, {
        managedServers: ["https://accounts.cloud.databricks.com/?o=456"],
      });
      assert.deepEqual(plain(await h.ipc.get("omnigent:get-recent-servers")(setupEvent(h))), [
        pickedListed,
      ]);
    });

    it("forgets the workspace through the pick it's listed as", async (t) => {
      const h = await joinThroughAccount(t);
      const remaining = await h.ipc.get("omnigent:forget-recent-server")(
        setupEvent(h),
        pickedListed,
      );
      assert.deepEqual(plain(remaining), []);
      assert.deepEqual(saved(h).recent_servers, []);
      assert.deepEqual(saved(h).server_labels, {});
    });

    it("drops the label when the workspace host is picked directly", async (t) => {
      const h = await joinThroughAccount(t);
      await h.ipc.get("omnigent:set-server-url")(setupEvent(h), workspace);
      assert.deepEqual(saved(h).server_labels, {});
      assert.deepEqual(plain(await h.ipc.get("omnigent:get-recent-servers")(setupEvent(h))), [
        `${workspaceOrigin}/`,
      ]);
    });

    it("records no label when the connect fails", async (t) => {
      const h = loadNavigationHarness({
        serverUrl: picked,
        databricksMode: "browser",
        ensureSession: async () => {
          throw new Error("sign-in failed");
        },
      });
      t.after(h.cleanup);
      h.api.registerIpc();
      await assert.rejects(h.ipc.get("omnigent:set-server-url")(setupEvent(h), picked));
      assert.equal(saved(h).server_labels, undefined);
    });
  });

  it("fetches the selected workspace's manifest after an account-first login", async (t) => {
    const account = "https://accounts.cloud.databricks.com/omnigent";
    const h = loadNavigationHarness({
      serverUrl: account,
      databricksMode: "browser",
      ensureSession: async () => new URL(workspace).origin,
    });
    t.after(h.cleanup);
    await h.api.loadServerUrl(h.win, account, undefined, { interactive: true });
    assert.deepEqual(h.calls.loadURL, [[workspace]]);
    assert.deepEqual(h.calls.manifests, [workspace]);
    assert.equal(h.api.windows.get(h.win).origin, new URL(workspace).origin);
  });

  it("attributes an account-first landing failure to the resolved workspace", async (t) => {
    const events = [];
    t.mock.method(require("../src/diagnostics").diagnostics, "record", (...args) =>
      events.push(args),
    );
    const account = "https://accounts.cloud.databricks.com/omnigent";
    const h = loadNavigationHarness({
      serverUrl: account,
      databricksMode: "browser",
      ensureSession: async () => new URL(workspace).origin,
      loadURL: async () => {
        throw new Error("landing failed");
      },
    });
    t.after(h.cleanup);
    await assert.rejects(
      h.api.loadServerUrl(h.win, account, undefined, { interactive: true }),
      /landing failed/,
    );
    assert.ok(
      events.some(
        ([event, fields]) =>
          event === "connection_result" &&
          fields.outcome === "failed" &&
          fields.origin === new URL(workspace).origin,
      ),
    );
  });

  it("reports authentication and cancels only the owning setup window's matching request", async (t) => {
    let signal;
    const h = loadNavigationHarness({
      serverUrl: workspace,
      databricksMode: "browser",
      ensureSession: (_ses, _origin, options) =>
        new Promise((_resolve, reject) => {
          signal = options.signal;
          signal.addEventListener("abort", () => reject(signal.reason), { once: true });
        }),
    });
    t.after(h.cleanup);
    h.api.registerIpc();
    const event = { sender: h.webContents, senderFrame: { url: `file://${h.api.SETUP_PAGE}` } };
    const connecting = h.ipc.get("omnigent:set-server-url")(event, workspace, {
      requestId: "login-1",
    });
    await tick();
    assert.deepEqual(
      h.calls.progress.map((p) => p.data.phase),
      ["connecting", "authenticating"],
    );
    assert.equal(h.ipc.get("omnigent:cancel-server-connection")(event, "wrong-id"), false);
    assert.equal(
      h.ipc.get("omnigent:cancel-server-connection")({ ...event, sender: {} }, "login-1"),
      false,
    );
    assert.throws(
      () =>
        h.ipc.get("omnigent:cancel-server-connection")(
          {
            sender: h.webContents,
            senderFrame: { url: workspace },
          },
          "login-1",
        ),
      /setup page/,
    );
    assert.equal(signal.aborted, false);
    assert.equal(h.ipc.get("omnigent:cancel-server-connection")(event, "login-1"), true);
    assert.equal((await connecting).cancelled, true);
    assert.equal(signal.aborted, true);
    assert.deepEqual(h.calls.loadURL, []);
    assert.deepEqual(h.calls.loadFile, []);
    assert.equal(h.api.windows.get(h.win).origin, null);
  });

  it("can cancel URL preflight before OAuth begins", async (t) => {
    let signal;
    const h = loadNavigationHarness({
      serverUrl: workspace,
      databricksMode: "browser",
      expandWorkspace: (_url, options) =>
        new Promise((_resolve, reject) => {
          signal = options.signal;
          signal.addEventListener("abort", () => reject(signal.reason), { once: true });
        }),
    });
    t.after(h.cleanup);
    h.api.registerIpc();
    h.api.pinWindow(h.win, null);
    const event = { sender: h.webContents, senderFrame: { url: `file://${h.api.SETUP_PAGE}` } };
    const connecting = h.ipc.get("omnigent:set-server-url")(event, workspace, {
      requestId: "preflight",
    });
    h.ipc.get("omnigent:cancel-server-connection")(event, "preflight");
    assert.equal((await connecting).cancelled, true);
    assert.equal(signal.aborted, true);
    assert.deepEqual(h.calls.auth, []);
    assert.deepEqual(h.calls.loadURL, []);
    assert.deepEqual(
      h.calls.progress.map((p) => p.data.phase),
      ["connecting"],
    );
  });

  it("ignores a late cancelled login result after the user starts a new attempt", async (t) => {
    const pending = [];
    const h = loadNavigationHarness({
      serverUrl: workspace,
      databricksMode: "browser",
      ensureSession: (_ses, origin, options) =>
        new Promise((resolve) => {
          pending.push({ resolve: () => resolve(origin), signal: options.signal });
        }),
    });
    t.after(h.cleanup);
    h.api.registerIpc();
    const event = { sender: h.webContents, senderFrame: { url: `file://${h.api.SETUP_PAGE}` } };
    const first = h.ipc.get("omnigent:set-server-url")(event, workspace, { requestId: "first" });
    await tick();
    h.ipc.get("omnigent:cancel-server-connection")(event, "first");
    const second = h.ipc.get("omnigent:set-server-url")(event, workspace, { requestId: "second" });
    await tick();
    assert.equal(h.ipc.get("omnigent:cancel-server-connection")(event, "first"), false);
    pending[0].resolve();
    assert.equal((await first).cancelled, true);
    assert.equal(pending[1].signal.aborted, false);
    assert.deepEqual(h.calls.loadURL, []);
    pending[1].resolve();
    await second;
    assert.deepEqual(h.calls.loadURL, [[workspace]]);
  });

  it("dismisses and unregisters the workspace picker when its login is cancelled", async (t) => {
    const h = loadNavigationHarness({ serverUrl: workspace });
    t.after(h.cleanup);
    h.api.registerIpc();
    const controller = new AbortController();
    const selection = h.api.pickWorkspaceForBridge(
      h.win,
      [{ workspaceId: "1", fqdn: new URL(workspace).hostname }],
      { signal: controller.signal },
    );
    const picker = h.pickers[0];
    assert.equal(h.ipc.get("workspacePicker:list")({ sender: picker.webContents }).length, 1);
    const rejected = assert.rejects(selection, (error) => error.name === "AbortError");
    controller.abort();
    await rejected;
    assert.equal(picker.isDestroyed(), true);
    assert.equal(h.ipc.get("workspacePicker:list")({ sender: picker.webContents }).length, 0);
  });

  it("ignores completion of an authentication attempt after switching servers", async (t) => {
    let finish;
    const h = loadNavigationHarness({
      serverUrl: workspace,
      databricksMode: "browser",
      ensureSession: () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    });
    t.after(h.cleanup);
    const pending = h.api.loadServerUrl(h.win, workspace, undefined, { interactive: true });
    await h.api.loadServerUrl(h.win, "https://server.example");
    const rejected = assert.rejects(pending, /superseded/);
    finish(new URL(workspace).origin);
    await rejected;
    assert.deepEqual(h.calls.loadURL, [["https://server.example"]]);
    assert.deepEqual(h.calls.loadFile, []);
  });
});

describe("browser permission wiring", () => {
  it("grants fullscreen only to the pinned server's top-level page", (t) => {
    const serverUrl = "https://server.example/omnigent";
    const h = loadNavigationHarness({ serverUrl });
    t.after(h.cleanup);
    h.webContents.isDestroyed = () => false;
    h.api.registerPermissions();
    const ses = h.electron.session.defaultSession;
    const request = (permission, requestingUrl) => {
      let granted;
      ses.request(h.webContents, permission, (value) => (granted = value), { requestingUrl });
      return granted;
    };
    assert.equal(ses.check(h.webContents, "fullscreen", serverUrl), true);
    assert.equal(request("fullscreen", `${serverUrl}/c/session`), true);
    assert.equal(request("fullscreen", "https://foreign.example/video"), false);
    assert.equal(ses.check(h.webContents, "fullscreen", "https://foreign.example"), false);
    assert.equal(ses.check(null, "fullscreen", serverUrl), false);
    assert.equal(request("clipboard-read", serverUrl), false);
    h.setUrl("https://foreign.example");
    assert.equal(request("fullscreen", serverUrl), false);
    assert.equal(ses.check(h.webContents, "fullscreen", serverUrl), false);
  });

  for (const [platform, cookieImport] of [
    ["linux", false],
    ["darwin", true],
  ]) {
    it(`installs isolated consent handlers before construction and only prompts for the visible pane on ${platform}`, async () => {
      const h = loadNavigationHarness({
        registerFallbacks: false,
        realBrowserRegistry: true,
        platform,
      });
      try {
        const sessions = new Map();
        const prompts = h.permissionPromptCalls.show;
        h.win.isVisible = () => true;
        h.win.isMinimized = () => false;
        h.electron.dialog.showMessageBox = () => assert.fail("must not use the OS alert");
        h.electron.session.fromPartition = (partition) => {
          if (!sessions.has(partition)) {
            const ses = {
              setPermissionRequestHandler: (handler) => (ses.request = handler),
              setPermissionCheckHandler: (handler) => (ses.check = handler),
              webRequest: {
                onBeforeRequest() {},
                onBeforeSendHeaders() {},
                onHeadersReceived() {},
              },
            };
            sessions.set(partition, ses);
          }
          return sessions.get(partition);
        };
        h.electron.createWebContentsView = function (opts) {
          const ses = sessions.get(opts.webPreferences.partition);
          assert.equal(typeof ses.request, "function");
          assert.equal(typeof ses.check, "function");
          assert.equal(path.basename(opts.webPreferences.preload), "browser_view_preload.js");
          const wc = new EventEmitter();
          let url = "about:blank";
          Object.assign(wc, {
            ipc: new EventEmitter(),
            mainFrame: {},
            session: ses,
            getURL: () => url,
            isDestroyed: () => false,
            setWindowOpenHandler() {},
            loadURL: (value) => (url = value),
          });
          return { webContents: wc, setVisible() {}, setBounds() {}, getBounds: () => ({}) };
        };
        const registry = h.api.createBrowserRegistryForWindow(h.win);
        const a = registry.openOrNavigate("a", "https://login.example").entry.view.webContents;
        const b = registry.openOrNavigate("b", "https://login.example").entry.view.webContents;
        assert.notEqual(a.session, b.session);
        const check = (wc) =>
          wc.session.check(wc, "loopback-network", wc.getURL(), { isMainFrame: true });
        assert.equal(check(a), false, "detached panes cannot prompt");
        registry.setActive("a");
        registry.setSuppressed(true);
        assert.equal(check(a), false, "overlaid panes cannot prompt");
        registry.setSuppressed(false);
        assert.equal(check(b), false, "background conversations cannot prompt");
        await new Promise(setImmediate);
        assert.equal(prompts.length, 0);
        assert.equal(check(a), false);
        await new Promise(setImmediate);
        assert.equal(prompts.length, 1);
        assert.equal(prompts[0].parent, h.win);
        assert.equal(prompts[0].origin, "https://login.example");
        assert.equal(prompts[0].reload, true);
        assert.equal(check(b), false, "Deny is shared across conversations");
        const dismissals = h.permissionPromptCalls.dismiss.length;
        registry.setSuppressed(true);
        registry.setActive("b");
        assert.equal(h.permissionPromptCalls.dismiss.length, dismissals + 2);
        registry.setSuppressed(false);
        registry.setActive("a");
        a.ipc.emit("omnigent:browser-webauthn-pending", { senderFrame: a.mainFrame }, true);
        await until(() => prompts.length === 2, "a waiting security-key request shows the notice");
        assert.equal(prompts[1].kind, "security-key");
        assert.equal(prompts[1].parent, h.win);
        assert.equal(prompts[1].origin, "https://login.example");
        assert.equal(prompts[1].cookieImport, cookieImport);
        assert.equal(h.electron.session.defaultSession.request, undefined);
        assert.equal(h.electron.session.defaultSession.check, undefined);
      } finally {
        h.cleanup();
      }
    });
  }

  it("leaves WebAuthn in Windows Browser tabs to the system dialog", () => {
    const h = loadNavigationHarness({
      registerFallbacks: false,
      realBrowserRegistry: true,
      platform: "win32",
    });
    try {
      h.electron.session.fromPartition = () => ({
        setPermissionRequestHandler() {},
        setPermissionCheckHandler() {},
        webRequest: { onBeforeRequest() {}, onBeforeSendHeaders() {}, onHeadersReceived() {} },
      });
      const preloads = [];
      h.electron.createWebContentsView = (opts) => {
        preloads.push(opts.webPreferences.preload);
        const wc = Object.assign(new EventEmitter(), {
          ipc: new EventEmitter(),
          setWindowOpenHandler() {},
          loadURL() {},
        });
        return { webContents: wc, setVisible() {}, setBounds() {}, getBounds: () => ({}) };
      };
      const registry = h.api.createBrowserRegistryForWindow(h.win);
      const tab = registry.openOrNavigate("browser-tab:conv:t1", "https://login.example/").entry;
      assert.deepEqual(preloads, [undefined]);
      assert.equal(tab.view.webContents.ipc.listenerCount("omnigent:browser-webauthn-pending"), 0);
    } finally {
      h.cleanup();
    }
  });

  it("guards each agent partition's network requests through its own Chromium session", async () => {
    const h = loadNavigationHarness({ registerFallbacks: false, realBrowserRegistry: true });
    try {
      const sessions = new Map();
      const dns = { "lvh.me": "127.0.0.1", "example.com": "93.184.215.14" };
      h.electron.session.fromPartition = (partition) => {
        if (!sessions.has(partition)) {
          const ses = {
            installs: [],
            lookups: [],
            dns: { ...dns },
            setPermissionRequestHandler() {},
            setPermissionCheckHandler() {},
            webRequest: {
              onBeforeRequest: (filter, fn) => ses.installs.push(["request", filter, fn]),
              onBeforeSendHeaders: (filter, fn) => ses.installs.push(["sendHeaders", filter, fn]),
              onHeadersReceived: (filter, fn) => ses.installs.push(["headers", filter, fn]),
            },
            resolveHost: async (host) => {
              ses.lookups.push(host);
              return {
                endpoints: ses.dns[host] ? [{ address: ses.dns[host], family: "ipv4" }] : [],
              };
            },
            resolveProxy: async () => "DIRECT",
          };
          sessions.set(partition, ses);
        }
        return sessions.get(partition);
      };
      let nextId = 1;
      const partitions = [];
      h.electron.createWebContentsView = function (opts) {
        partitions.push(opts.webPreferences.partition);
        const wc = Object.assign(new EventEmitter(), {
          id: nextId++,
          ipc: new EventEmitter(),
          mainFrame: {},
          setWindowOpenHandler() {},
          loadURL() {},
        });
        return { webContents: wc, setVisible() {}, setBounds() {}, getBounds: () => ({}) };
      };
      const registry = h.api.createBrowserRegistryForWindow(h.win);
      const agent = registry.openOrNavigate("conv", "https://example.com/", undefined, {
        agent: true,
      }).entry.view.webContents;
      registry.openOrNavigate("browser-tab:conv:t1", "https://example.com/");
      assert.equal(partitions[0], partitions[1], "a session's tabs share one partition");
      const ses = sessions.get(partitions[0]);
      assert.deepEqual(
        // main.js runs in its own vm realm, so copy its arrays before deepEqual.
        ses.installs.map(([kind, filter]) => [kind, [...filter.urls], filter.types]),
        [
          ["request", ["http://*/*", "https://*/*", "ws://*/*", "wss://*/*"], undefined],
          ["sendHeaders", ["http://*/*", "https://*/*", "ws://*/*", "wss://*/*"], undefined],
          ["headers", ["http://*/*", "https://*/*", "ws://*/*", "wss://*/*"], undefined],
        ],
        "installed once per partition, with every resource type reaching each network hook",
      );
      // Round-trip through JSON so objects from main.js's vm realm compare.
      const decide = (kind, details, session = ses, view = agent) =>
        new Promise((resolve) => {
          const [, , fn] = session.installs.find(([k]) => k === kind);
          fn({ webContentsId: view.id, ...details }, (response) =>
            resolve(JSON.parse(JSON.stringify(response))),
          );
        });
      // Each listener forwards the registry's decision; the address and proxy
      // matrices live in the policy and registry tests.
      const next = "https://example.com/next";
      assert.deepEqual(await decide("request", { url: next }), { cancel: false });
      assert.deepEqual(await decide("request", { url: "http://lvh.me:8899/" }), { cancel: true });
      assert.deepEqual(await decide("sendHeaders", { url: next, requestHeaders: {} }), {
        requestHeaders: { "Cache-Control": "no-cache" },
      });
      assert.deepEqual(await decide("headers", { url: next, ip: "127.0.0.1" }), { cancel: true });
      ses.lookups.length = 0;
      const worker = { webContentsId: 0, resourceType: "script" };
      assert.deepEqual(
        await decide("request", { ...worker, url: "http://169.254.169.254/worker.js" }),
        { cancel: true },
        "a worker without a view ID is guarded using its partition",
      );
      assert.deepEqual(await decide("sendHeaders", { ...worker, url: next, requestHeaders: {} }), {
        requestHeaders: { "Cache-Control": "no-cache" },
      });
      assert.deepEqual(await decide("headers", { ...worker, url: next, ip: "127.0.0.1" }), {
        cancel: true,
      });
      assert.deepEqual(await decide("request", { url: next, resourceType: "xhr" }), {
        cancel: false,
      });
      assert.deepEqual(ses.lookups, ["example.com"], "subresources resolve DNS before sending");
      ses.lookups.length = 0;
      assert.deepEqual(
        await decide("request", { url: "ws://lvh.me/live", resourceType: "webSocket" }),
        { cancel: true },
      );
      assert.deepEqual(ses.lookups, ["lvh.me"], "WebSocket handshakes resolve DNS first");
      ses.lookups.length = 0;
      ses.resolveProxy = async () => {
        throw new Error("proxy lookup failed");
      };
      assert.deepEqual(
        await decide("headers", { url: next, ip: "10.0.0.2" }),
        { cancel: true },
        "a failed check cancels",
      );
      const firstHop = await registry.checkAgentNavigation("conv", "http://lvh.me:8899/", null);
      assert.equal(firstHop.ok, false, "the IPC first hop resolves through the same session");
      const otherAgent = registry.openOrNavigate("other-conv", "https://example.com/", undefined, {
        agent: true,
      }).entry.view.webContents;
      assert.notEqual(partitions[2], partitions[0], "conversations use independent partitions");
      const otherSession = sessions.get(partitions[2]);
      assert.notEqual(otherSession, ses);
      assert.deepEqual(
        otherSession.installs.map(([kind, filter]) => [kind, [...filter.urls], filter.types]),
        ses.installs.map(([kind, filter]) => [kind, [...filter.urls], filter.types]),
        "each independent session receives all network hooks",
      );
      otherSession.dns["example.com"] = "127.0.0.1";
      ses.lookups.length = 0;
      otherSession.lookups.length = 0;
      assert.deepEqual(await decide("request", { url: next }, otherSession, otherAgent), {
        cancel: true,
      });
      assert.deepEqual(otherSession.lookups, ["example.com"]);
      assert.deepEqual(ses.lookups, [], "the second session never resolves through the first");
      assert.deepEqual(await decide("request", { url: next }), { cancel: false });
      assert.deepEqual(ses.lookups, ["example.com"]);
      assert.deepEqual(
        otherSession.lookups,
        ["example.com"],
        "the first session stays independent",
      );
      assert.deepEqual(
        await decide("sendHeaders", { url: next, requestHeaders: {} }, otherSession, otherAgent),
        { requestHeaders: { "Cache-Control": "no-cache" } },
      );
      assert.deepEqual(
        await decide("headers", { url: next, ip: "127.0.0.1" }, otherSession, otherAgent),
        { cancel: true },
      );
    } finally {
      h.cleanup();
    }
  });
});

describe("setup clipboard IPC wiring", () => {
  it("exposes a narrow copy action through the setup bridge", () => {
    assert.match(
      preloadSource,
      /copyText:\s*\(text\)\s*=>\s*ipcRenderer\.invoke\("omnigent:copy-setup-text",\s*text\)/,
    );
  });

  it("checks the setup-page sender before writing to the clipboard", () => {
    assert.match(
      liveCode,
      /ipcMain\.handle\("omnigent:copy-setup-text",[\s\S]{0,200}!isSetupPageSender\(event\)[\s\S]{0,300}clipboard\.writeText\(text\)/,
    );
  });

  it("settles the copy only after the asynchronous clipboard write", async (t) => {
    const written = [];
    let failureMessage = null;
    const h = loadNavigationHarness({
      clipboardWriteText: async (text) => {
        await new Promise((resolve) => {
          setImmediate(resolve);
        });
        if (failureMessage) throw new Error(failureMessage);
        written.push(text);
      },
    });
    t.after(h.cleanup);
    h.api.registerIpc();
    const copy = h.ipc.get("omnigent:copy-setup-text");
    const event = { sender: h.webContents, senderFrame: { url: `file://${h.api.SETUP_PAGE}` } };

    await copy(event, "https://host.example/ml/omnigents");
    assert.deepEqual(written, ["https://host.example/ml/omnigents"]);

    failureMessage = "clipboard unavailable";
    await assert.rejects(copy(event, "https://other.example"), /clipboard unavailable/);
  });
});

describe("macOS activation wiring", () => {
  it("counts main shell windows instead of utility windows or panels", () => {
    assert.match(liveCode, /app\.on\("activate"[\s\S]{0,500}mainWindows\(\)\.length === 0/);
    assert.doesNotMatch(
      liveCode,
      /app\.on\("activate"[\s\S]{0,500}BrowserWindow\.getAllWindows\(\)\.length === 0/,
    );
  });
});

describe("panel windows", () => {
  const savedBounds = (h) =>
    fs.existsSync(h.settingsPath)
      ? JSON.parse(fs.readFileSync(h.settingsPath, "utf8")).window_bounds
      : undefined;

  it("builds a main window by default, which app-level actions target", (t) => {
    const h = loadNavigationHarness();
    t.after(h.cleanup);
    h.api.createWindow();
    h.electron.BrowserWindow.getFocusedWindow = () => h.win;
    assert.equal(h.api.windows.get(h.win).role, "main");
    assert.equal(h.api.mainWindows().length, 1);
    assert.equal(h.api.mainWindows()[0], h.win);
    assert.equal(h.api.activeWindow(), h.win);
    assert.equal(h.calls.overlays, 1);
    assert.equal(h.calls.windowOptions.at(-1).minWidth, 480);
    h.emitWindow("close");
    assert.deepEqual(savedBounds(h), { x: 0, y: 0, width: 1280, height: 860, maximized: false });
  });

  it("tracks a panel without targeting it or saving its bounds as the main window's", (t) => {
    const h = loadNavigationHarness();
    t.after(h.cleanup);
    // The main window's saved place must neither size the panel nor be overwritten by it.
    const mainBounds = { x: 40, y: 50, width: 1400, height: 900, maximized: false };
    fs.writeFileSync(h.settingsPath, JSON.stringify({ window_bounds: mainBounds }));
    h.api.createWindow("https://host.example/ml/omnigents", {
      role: "panel",
      windowOptions: {
        type: "panel",
        width: 560,
        height: 300,
        webPreferences: {
          preload: "/tmp/other.js",
          contextIsolation: false,
          nodeIntegration: true,
          webviewTag: true,
        },
      },
    });
    h.electron.BrowserWindow.getFocusedWindow = () => h.win;
    assert.equal(h.api.windows.get(h.win).role, "panel");
    assert.equal(h.api.windows.get(h.win).origin, "https://host.example");
    assert.equal(h.api.mainWindows().length, 0);
    assert.equal(h.api.activeWindow(), null);
    // A caller's webPreferences must never weaken the shell's isolation.
    const options = h.calls.windowOptions.at(-1);
    assert.equal(options.type, "panel");
    assert.equal(options.width, 560);
    assert.equal(options.minWidth, undefined);
    assert.equal(options.titleBarStyle, undefined);
    assert.match(options.webPreferences.preload, /src[\\/]preload\.js$/);
    assert.equal(options.webPreferences.contextIsolation, true);
    assert.equal(options.webPreferences.nodeIntegration, false);
    assert.equal(options.webPreferences.webviewTag, undefined);
    assert.equal(options.x, undefined);
    assert.equal(h.calls.overlays, undefined);
    h.emitWindow("close");
    assert.deepEqual(savedBounds(h), mainBounds);
  });

  for (const [platform, otherMain, destroysPanel] of [
    ["linux", false, true],
    ["linux", true, false],
    ["darwin", false, false],
  ]) {
    const when = otherMain ? "while another main window stays open" : "with the last main window";
    it(`${destroysPanel ? "destroys" : "keeps"} panels ${when} on ${platform}`, (t) => {
      const h = loadNavigationHarness({ platform });
      t.after(h.cleanup);
      h.api.createWindow();
      if (otherMain) h.api.windows.set({ isDestroyed: () => false }, { role: "main" });
      let destroyed = 0;
      const panel = { isDestroyed: () => false, destroy: () => (destroyed += 1) };
      h.api.windows.set(panel, { origin: "https://host.example", role: "panel" });
      h.emitWindow("closed");
      assert.equal(destroyed, destroysPanel ? 1 : 0);
    });
  }
});

describe("managed server preference wiring", () => {
  it("exposes managed servers only through the setup-page bridge", () => {
    assert.match(
      preloadSource,
      /getManagedServers:\s*\(\)\s*=>\s*ipcRenderer\.invoke\("omnigent:get-managed-servers"\)/,
    );
    assert.match(
      liveCode,
      /ipcMain\.handle\("omnigent:get-managed-servers"[\s\S]{0,180}!isSetupPageSender\(event\)[\s\S]{0,180}return managedServerUrls\(\)/,
    );
  });

  it("offers the onboarding remote environment only behind the host picker's gate plus arca", () => {
    assert.match(
      preloadSource,
      /getRunnerOptions:\s*\(url\)\s*=>\s*ipcRenderer\.invoke\("omnigent:get-runner-options",\s*url\)/,
    );
    assert.match(
      liveCode,
      /ipcMain\.handle\("omnigent:get-runner-options"[\s\S]{0,120}!isSetupPageSender\(event\)[\s\S]{0,200}typeof url === "string" &&\s*databricksInternalFeaturesEnabled\(\) &&\s*isDatabricksManagedServerUrl\(url\);\s*return \{ remote: internal && arca\.resolveArcaPath\(\) !== null, bundledCli: internal \}/,
    );
  });

  it("wires the onboarding connect to the page, and signs in before connecting a laptop", () => {
    assert.match(
      preloadSource,
      /connectRunner:\s*\(url, runner\)\s*=>\s*ipcRenderer\.invoke\("omnigent:connect-runner",\s*url,\s*runner\)/,
    );
    // The harness's host stubs can't observe this order; the remote path's
    // gates, opt-in and cancellation are exercised through the harness.
    const start = liveCode.indexOf('ipcMain.handle("omnigent:connect-runner"');
    const end = liveCode.indexOf('ipcMain.handle("omnigent:copy-setup-text"');
    assert.ok(start >= 0 && end > start, "connect-runner handler not found before copy-setup-text");
    const handler = liveCode.slice(start, end);
    assert.match(
      handler,
      /hostCliCommand\(target\)[\s\S]*serverManager\.ensureServerAuth\(cliCommand, target,[\s\S]*serverManager\.ensureHostConnected\(cliCommand, target\)/,
    );
  });

  it("exposes the onboarding runner handoff to the page", () => {
    assert.match(
      preloadSource,
      /takeOnboardingRunner:\s*\(\)\s*=>\s*ipcRenderer\.invoke\("omnigent:take-onboarding-runner"\)/,
    );
  });

  it("preserves a managed path while still expanding bare workspace roots", () => {
    assert.match(
      liveCode,
      /function resolveConnectTarget\(url, options\)[\s\S]{0,160}expandDatabricksWorkspaceUrl\(managedTarget \?\? normalizeUrl\(url\), options\)/,
    );
    assert.match(
      liveCode,
      /ipcMain\.handle\("omnigent:set-server-url"[\s\S]{0,1200}await resolveConnectTarget\(url, \{ signal \}\)/,
    );
  });

  it("returns managed choices in the connected-server picker", () => {
    const managed = "https://managed.example.com/";
    const h = loadNavigationHarness({
      serverUrl: "https://host.example/",
      managedServers: [managed],
      managedServerNames: { [managed]: "Team" },
    });
    try {
      h.api.registerIpc();
      fs.writeFileSync(
        h.settingsPath,
        JSON.stringify({ recent_servers: ["https://host.example/", `${managed}omnigent`] }),
      );
      const picker = h.ipc.get("omnigent:get-server-picker")({
        sender: h.webContents,
        senderFrame: { url: "https://host.example/" },
      });
      // JSON round trip: the handler's arrays come from the harness's VM realm.
      const plain = JSON.parse(JSON.stringify(picker));
      assert.deepEqual(plain.managedServers, [managed]);
      assert.deepEqual(plain.managedServerNames, { [managed]: "Team" });
      // A recent the organization already provides is listed once, as managed.
      assert.deepEqual(plain.recentServers, ["https://host.example/"]);
    } finally {
      h.cleanup();
    }
  });

  it("serves managed server names to the setup page only", () => {
    const managed = "https://managed.example.com/";
    const h = loadNavigationHarness({ managedServerNames: { [managed]: "Team" } });
    try {
      h.api.registerIpc();
      const names = h.ipc.get("omnigent:get-managed-server-names");
      const setup = { sender: h.webContents, senderFrame: { url: `file://${h.api.SETUP_PAGE}` } };
      assert.deepEqual(JSON.parse(JSON.stringify(names(setup))), { [managed]: "Team" });
      assert.throws(
        () => names({ sender: h.webContents, senderFrame: { url: "https://host.example/" } }),
        /only available to the setup page/,
      );
    } finally {
      h.cleanup();
    }
  });

  it("allows switching only to a recent or currently managed target", () => {
    assert.match(
      liveCode,
      /ipcMain\.handle\("omnigent:switch-server"[\s\S]{0,500}knownRecent[\s\S]{0,200}managedServerUrls\(\)\.includes\(url\)[\s\S]{0,150}!knownRecent\s*&&\s*!knownManaged/,
    );
  });

  it("renders organization-provided servers separately on setup", () => {
    assert.match(setupSource, /Provided by your organization/);
    assert.match(setupSource, /setup\s*\.getManagedServers\(\)/);
  });
});

describe("managed local-host CLI wiring", () => {
  it("selects isaac omni only behind the managed features flag and managed server gate", () => {
    assert.match(
      liveCode,
      /function hostCliCommand\(serverUrl\)[\s\S]{0,300}databricksInternalFeaturesEnabled\(\)[\s\S]{0,120}isDatabricksManagedServerUrl\(serverUrl\)[\s\S]{0,300}prefixArgs:\s*\["omni"\]/,
    );
  });

  it("uses the selected command for identity availability and every host action", () => {
    assert.match(
      liveCode,
      /host-get-identity[\s\S]{0,350}Boolean\(hostCliCommand\(senderServerUrl\(event\)\)\)/,
    );
    assert.match(
      liveCode,
      /host-control[\s\S]{0,450}const cliCommand = hostCliCommand\(serverUrl\)[\s\S]{0,1400}ensureServerAuth\(cliCommand, serverUrl\)[\s\S]{0,400}ensureHostConnected\(cliCommand, serverUrl\)[\s\S]{0,300}disconnectHost\(cliCommand, serverUrl\)/,
    );
  });

  it("disables CLI customization in main and explains managed policy in the setup dialog", () => {
    assert.match(
      liveCode,
      /omnigent:set-cli-path[\s\S]{0,300}databricksInternalFeaturesEnabled\(\)[\s\S]{0,250}customizationDisabled:\s*true[\s\S]{0,80}accepted:\s*false/,
    );
    assert.match(
      liveCode,
      /omnigent:browse-cli-path[\s\S]{0,250}databricksInternalFeaturesEnabled\(\)\) return null/,
    );
    assert.match(
      liveCode,
      /omnigent:cli-reset-path[\s\S]{0,250}databricksInternalFeaturesEnabled\(\)[\s\S]{0,250}customizationDisabled:\s*true/,
    );
    assert.match(setupSource, /cliGear\.hidden = false/);
    assert.match(setupSource, /cliManaged\.hidden = !cliCustomizationDisabled/);
    assert.match(setupSource, /cliPathInput\.disabled = cliCustomizationDisabled/);
    assert.match(setupSource, /cliBrowse\.disabled = cliCustomizationDisabled/);
    assert.match(setupSource, /cliRedetect\.disabled = cliCustomizationDisabled/);
    assert.match(setupSource, /Managed by your organization/);
  });
});

describe("Debug → Custom Request Headers (src/main.js)", () => {
  const server = "https://host.example";
  const HEADERS = [{ name: "X-Route-Selector", value: "instance-7" }];

  function harness(t, options = {}) {
    const h = loadNavigationHarness({ serverUrl: `${server}/ml/omnigents`, ...options });
    t.after(h.cleanup);
    h.electron.BrowserWindow.getFocusedWindow = () => h.win;
    return h;
  }

  /** The request hook main.js hands to the session's single header listener. */
  function requestHook(h) {
    h.api.registerLocalhostAccess();
    return h.calls.localhostCors[3];
  }

  it("adds the saved headers to a connected server's requests only", (t) => {
    const h = harness(t);
    fs.writeFileSync(h.settingsPath, JSON.stringify({ custom_request_headers: HEADERS }));
    const hook = requestHook(h);

    assert.deepEqual(hook({ url: `${server}/v1/sessions`, requestHeaders: { Accept: "*/*" } }), {
      Accept: "*/*",
      "X-Route-Selector": "instance-7",
    });
    assert.deepEqual(hook({ url: "wss://host.example/v1/stream", requestHeaders: {} }), {
      "X-Route-Selector": "instance-7",
    });
    assert.equal(hook({ url: "https://third-party.example/x.js", requestHeaders: {} }), null);
  });

  it("stops adding them once no window is connected to that server", (t) => {
    const h = harness(t);
    fs.writeFileSync(h.settingsPath, JSON.stringify({ custom_request_headers: HEADERS }));
    const hook = requestHook(h);
    h.api.pinWindow(h.win, null);
    assert.equal(hook({ url: `${server}/v1/sessions`, requestHeaders: {} }), null);
  });

  it("ignores saved headers and hides the menu item in a packaged build without developer mode", (t) => {
    const h = harness(t, { isPackaged: true, platform: "darwin" });
    fs.writeFileSync(h.settingsPath, JSON.stringify({ custom_request_headers: HEADERS }));
    h.api.buildMenu();

    // Only the Databricks App credential hook, on its narrow request listener.
    const hook = requestHook(h);
    assert.deepEqual(h.calls.localhostCors[4], [
      "https://*.databricksapps.com/*",
      "wss://*.databricksapps.com/*",
    ]);
    assert.equal(hook({ url: `${server}/v1/sessions`, requestHeaders: {} }), null);
    assert.equal(h.calls.appMenu.getMenuItemById("custom_request_headers"), null);
  });

  it("applies them in a packaged build that opted into developer mode", (t) => {
    const userDefaults = { DeveloperMode: true };
    const h = harness(t, { isPackaged: true, platform: "darwin", userDefaults });
    fs.writeFileSync(h.settingsPath, JSON.stringify({ custom_request_headers: HEADERS }));
    const hook = requestHook(h);
    assert.deepEqual(hook({ url: `${server}/v1/sessions`, requestHeaders: {} }), {
      "X-Route-Selector": "instance-7",
    });

    // Turned off while running: the menu item goes, and so do the headers.
    userDefaults.DeveloperMode = false;
    h.api.buildMenu();
    assert.equal(h.calls.appMenu.getMenuItemById("custom_request_headers"), null);
    assert.equal(hook({ url: `${server}/v1/sessions`, requestHeaders: {} }), null);
  });

  it("applies a save from the editor to the next request and to the menu", (t) => {
    const h = harness(t);
    const hook = requestHook(h);
    h.api.registerIpc();
    h.api.buildMenu();
    assert.equal(hook({ url: `${server}/v1/sessions`, requestHeaders: {} }), null);

    h.calls.appMenu.getMenuItemById("custom_request_headers").click();
    const editor = h.customHeaderEditors.at(-1);
    const event = { sender: editor.webContents, senderFrame: { url: editor.loadedUrl } };
    assert.deepEqual(h.ipc.get("omnigent:custom-request-headers-save")(event, HEADERS), {
      ok: true,
      headers: HEADERS,
    });

    assert.deepEqual(hook({ url: `${server}/v1/sessions`, requestHeaders: {} }), {
      "X-Route-Selector": "instance-7",
    });
    assert.deepEqual(
      JSON.parse(fs.readFileSync(h.settingsPath, "utf8")).custom_request_headers,
      HEADERS,
    );
    assert.equal(
      h.calls.appMenu.getMenuItemById("custom_request_headers").label,
      "Custom Request Headers (1 active)…",
    );

    // Clearing removes the setting rather than leaving an empty list behind.
    h.ipc.get("omnigent:custom-request-headers-save")(event, []);
    assert.equal(hook({ url: `${server}/v1/sessions`, requestHeaders: {} }), null);
    assert.equal(
      "custom_request_headers" in JSON.parse(fs.readFileSync(h.settingsPath, "utf8")),
      false,
    );
  });

  it("keeps the other settings on a save and refuses to overwrite an unreadable file", (t) => {
    const h = harness(t);
    h.api.registerIpc();
    h.api.buildMenu();
    h.calls.appMenu.getMenuItemById("custom_request_headers").click();
    const editor = h.customHeaderEditors.at(-1);
    const event = { sender: editor.webContents, senderFrame: { url: editor.loadedUrl } };
    const save = h.ipc.get("omnigent:custom-request-headers-save");

    fs.writeFileSync(h.settingsPath, JSON.stringify({ omnigent_path: "/opt/omnigent" }));
    assert.equal(save(event, HEADERS).ok, true);
    assert.deepEqual(JSON.parse(fs.readFileSync(h.settingsPath, "utf8")), {
      omnigent_path: "/opt/omnigent",
      custom_request_headers: HEADERS,
    });

    const malformed = '{ "omnigent_path": "/opt/omnigent", ';
    fs.writeFileSync(h.settingsPath, malformed);
    assert.throws(() => save(event, HEADERS));
    assert.equal(fs.readFileSync(h.settingsPath, "utf8"), malformed);
  });
});

describe("production developer-mode wiring (src/main.js)", () => {
  it("uses the same opt-in to enable the shell window's DevTools capability", () => {
    assert.match(liveCode, /webPreferences:\s*\{[\s\S]{0,400}devTools:\s*developerModeEnabled\(\)/);
  });
});

describe("workspace root bounce wiring (src/main.js)", () => {
  it("registers the bounce against the window's current pinned origin", () => {
    assert.match(
      liveCode,
      /registerWorkspaceRootBounce\(\s*win\.webContents,\s*\(\)\s*=>\s*pinnedOrigin\(win\)\s*\)/,
    );
  });
});

describe("reconnect overlay wiring (src/main.js)", () => {
  it("registers the overlay's IPC and keeps it above browser panes", () => {
    assert.match(liveCode, /reconnectOverlay\.registerIpc\(\)/);
    assert.match(
      liveCode,
      /attachToHost: \(view\) => \{\s*win\.contentView\.addChildView\(view\);\s*reconnectOverlay\.raise\(win\);/,
    );
  });
});

/** Wait until a window created by `createWindow` has issued its first load. */
async function waitForInitialLoad(harness) {
  for (let i = 0; i < 50 && harness.calls.loadURL.length === 0; i += 1) {
    // oxlint-disable-next-line no-await-in-loop -- polling the async connect.
    await new Promise((resolve) => {
      setImmediate(resolve);
    });
  }
  assert.ok(harness.calls.loadURL.length > 0, "the window never loaded its server");
}

describe("return-to-server banner wiring (src/main.js)", () => {
  it("registers the away watch against the window's current pinned origin", () => {
    assert.match(
      liveCode,
      /registerServerAwayWatch\(\s*win\.webContents,\s*\{[\s\S]{0,400}getPinnedOrigin:\s*\(\)\s*=>\s*\(?usesBrowserAuth\(pinnedOrigin\(win\)\)\s*\?\s*null\s*:\s*pinnedOrigin\(win\)/,
      [
        "src/main.js no longer registers registerServerAwayWatch in createWindow (it was",
        "removed or commented out). That watch is what shows the 'return to your server?'",
        "banner when an SSO flow navigates the window away from its server and doesn't",
        "bring it back. Re-add the call (the behavior lives in src/away_banner.js and",
        "src/return_banner.js); do not delete this test.",
      ].join(" "),
    );
  });

  it("registers the banner's IPC handlers", () => {
    assert.match(liveCode, /returnBanner\.registerIpc\(\)/);
  });

  it("shows the banner after a foreign commit outlasts the delay, hides on return", async () => {
    // End-to-end through the REAL createWindow + away_banner (return_banner
    // stubbed): the regression this guards is the banner never appearing
    // because a listener wasn't wired, the pin wasn't read, or the delay
    // option never reached the watch.
    const harness = loadNavigationHarness({ registerFallbacks: false });
    harness.api.setAwayBannerDelayMs(5);
    harness.api.createWindow("https://host.example/ml/omnigents");
    // The window's own load (after the manifest read) lands before any SSO hop.
    await waitForInitialLoad(harness);

    // SSO navigates the window to the IdP and leaves it there.
    harness.setUrl("https://company.okta.com/login");
    harness.emit("did-navigate", "https://company.okta.com/login", 200, "OK");
    await new Promise((resolve) => {
      setTimeout(resolve, 30);
    });

    // The window never committed an on-server page in this scenario, so the
    // offer falls back to the stored server URL.
    assert.equal(harness.bannerCalls.show.length, 1);
    assert.equal(harness.bannerCalls.show[0].win, harness.win);
    assert.equal(harness.bannerCalls.show[0].returnUrl, "https://host.example/ml/omnigents");

    // Coming back to the server hides the banner.
    harness.setUrl("https://host.example/ml/omnigents");
    harness.emit("did-navigate", "https://host.example/ml/omnigents", 200, "OK");
    assert.equal(harness.bannerCalls.hide, 1);
    harness.cleanup();
  });

  it("never offers a same-origin SSO gate page as the return target", async () => {
    // Regression: the Databricks workspace login page (login.html) is served
    // on the SAME origin as the pinned server. An origin-only watch recorded
    // it as the return target, and the banner offered to "go back" to the
    // login page the user was stuck behind.
    const harness = loadNavigationHarness({ registerFallbacks: false });
    harness.api.setAwayBannerDelayMs(5);
    harness.api.createWindow("https://host.example/ml/omnigents");
    // The window's own load (after the manifest read) lands before any SSO hop.
    await waitForInitialLoad(harness);

    harness.setUrl("https://host.example/ml/omnigents");
    harness.emit("did-navigate", "https://host.example/ml/omnigents", 200, "OK");
    harness.setUrl("https://host.example/login.html?next_url=%2Fml%2Fomnigents");
    harness.emit(
      "did-navigate",
      "https://host.example/login.html?next_url=%2Fml%2Fomnigents",
      200,
      "OK",
    );
    harness.setUrl("https://company.okta.com/login");
    harness.emit("did-navigate", "https://company.okta.com/login", 200, "OK");
    await new Promise((resolve) => {
      setTimeout(resolve, 30);
    });

    assert.equal(harness.bannerCalls.show.length, 1);
    assert.equal(harness.bannerCalls.show[0].returnUrl, "https://host.example/ml/omnigents");
    // Clean up the episode (hides the banner, cancels any re-arm).
    harness.setUrl("https://host.example/ml/omnigents");
    harness.emit("did-navigate", "https://host.example/ml/omnigents", 200, "OK");
    harness.cleanup();
  });

  it("does not show the banner for a quick SSO round-trip", async () => {
    const harness = loadNavigationHarness({ registerFallbacks: false });
    harness.api.setAwayBannerDelayMs(50);
    harness.api.createWindow("https://host.example/ml/omnigents");

    harness.setUrl("https://company.okta.com/login");
    harness.emit("did-navigate", "https://company.okta.com/login", 200, "OK");
    // The flow hands back to the server before the delay elapses.
    harness.setUrl("https://host.example/ml/omnigents");
    harness.emit("did-navigate", "https://host.example/ml/omnigents", 200, "OK");
    await new Promise((resolve) => {
      setTimeout(resolve, 100);
    });

    assert.equal(harness.bannerCalls.show.length, 0);
    harness.cleanup();
  });
});

describe("workspace chrome injection wiring (src/main.js)", () => {
  it("invokes registerWorkspaceChromeHide(win.webContents) as live code", () => {
    assert.match(
      liveCode,
      /registerWorkspaceChromeHide\(win\.webContents\)/,
      [
        "src/main.js no longer has a live registerWorkspaceChromeHide(win.webContents)",
        "call (it was removed or commented out). That call wires the did-finish-load",
        "listener that injects WORKSPACE_CHROME_HIDE_CSS to hide the Databricks workspace",
        "top-nav/switcher in the desktop window. Without it the switcher reappears and users",
        "can navigate out of Omnigent into other workspace apps. Re-add the call (the wiring",
        "is defined in src/workspace-chrome.js); do not delete this test.",
      ].join(" "),
    );
  });

  it("does not gate the wiring behind a URL/path check", () => {
    assert.doesNotMatch(
      liveCode,
      /registerWorkspaceChromeHide[\s\S]{0,200}(WORKSPACE_UI_PATH|pathname|startsWith)/,
      [
        "A URL/path gate was reintroduced around the chrome-hide wiring. It must stay",
        "UNCONDITIONAL: the original bug gated on pathname.startsWith(WORKSPACE_UI_PATH),",
        "which skipped injection on auth redirects and path variants and left the workspace",
        "switcher visible. The CSS targets .omnigent-app (workspace-embedded build only), so",
        "injecting on every load is a safe no-op elsewhere. See src/workspace-chrome.js.",
      ].join(" "),
    );
  });
});

describe("server selector default", () => {
  const devUrl = "http://localhost:5174/server-selector-v2.html";

  for (const [name, options, settings, v2] of [
    ["new macOS install with managed features", { internalFeatures: true }, null, true],
    [
      "existing macOS install with managed features",
      { internalFeatures: true },
      { recent_servers: ["https://team.example.com/"] },
      true,
    ],
    ["new public macOS install", {}, null, true],
    ["existing public macOS install", {}, { recent_servers: ["https://team.example.com/"] }, true],
    [
      "managed server presets without managed features",
      { managedServers: ["https://team.example.com/"] },
      null,
      true,
    ],
    ["Linux install", { platform: "linux", internalFeatures: true }, null, false],
    ["Windows install", { platform: "win32", internalFeatures: true }, null, false],
    [
      "unpackaged macOS build with managed features",
      { isPackaged: false, internalFeatures: true },
      null,
      true,
    ],
    ["unpackaged public macOS build", { isPackaged: false }, null, true],
    ["null selector preference", { internalFeatures: true }, { server_selector_v2: null }, true],
    [
      "explicit V2 preference outside the default rollout",
      { platform: "win32" },
      { server_selector_v2: true },
      true,
    ],
    [
      "explicit legacy preference",
      { internalFeatures: true },
      { server_selector_v2: false },
      false,
    ],
  ]) {
    it(`opens the expected selector for ${name}`, async () => {
      const h = loadNavigationHarness({
        isPackaged: true,
        platform: "darwin",
        env: { OMNIGENT_SERVER_SELECTOR_V2_DEV_URL: devUrl },
        ...options,
      });
      try {
        if (settings) fs.writeFileSync(h.settingsPath, JSON.stringify(settings));
        h.api.createWindow();
        if (v2 && !h.electron.app.isPackaged) {
          await until(() => h.calls.loadURL.length > 0, "dev selector load");
          assert.equal(h.calls.loadURL[0][0], devUrl);
          assert.equal(h.calls.loadFile.length, 0);
        } else {
          await until(() => h.calls.loadFile.length > 0, "setup page load");
          assert.equal(
            h.calls.loadFile[0][0],
            v2 ? h.api.SERVER_SELECTOR_V2_PAGE : h.api.SETUP_PAGE,
          );
          assert.equal(h.calls.loadURL.length, 0);
        }
      } finally {
        h.cleanup();
      }
    });
  }

  it("falls back to bundled V2 when the macOS dev server with managed features is unavailable", async () => {
    const h = loadNavigationHarness({
      internalFeatures: true,
      env: { OMNIGENT_SERVER_SELECTOR_V2_DEV_URL: devUrl },
      loadURL: async () => {
        throw new Error("Dev server unavailable");
      },
    });
    try {
      await h.api.loadSetupPage(h.win);
      assert.equal(h.calls.loadURL[0][0], devUrl);
      assert.equal(h.calls.loadFile[0][0], h.api.SERVER_SELECTOR_V2_PAGE);
    } finally {
      h.cleanup();
    }
  });

  it("persists switching to legacy and back to V2", async () => {
    const h = loadNavigationHarness({ isPackaged: true, internalFeatures: true });
    try {
      h.api.registerIpc();
      await h.api.loadSetupPage(h.win, "error=offline&ephemeral=1");
      assert.equal(h.calls.loadFile[0][0], h.api.SERVER_SELECTOR_V2_PAGE);
      assert.equal(h.calls.loadFile[0][1].search, "error=offline&ephemeral=1");
      for (const [enabled, page] of [
        [false, h.api.SETUP_PAGE],
        [true, h.api.SERVER_SELECTOR_V2_PAGE],
      ]) {
        const previousLoads = h.calls.loadFile.length;
        h.ipc.get("omnigent:set-server-selector-v2")(
          {
            sender: h.webContents,
            senderFrame: { url: h.webContents.getURL() },
          },
          enabled,
        );
        // oxlint-disable-next-line no-await-in-loop -- Each toggle reloads the sending page.
        await until(() => h.calls.loadFile.length > previousLoads, "selector switch");
        assert.equal(h.calls.loadFile.at(-1)[0], page);
        assert.equal(
          JSON.parse(fs.readFileSync(h.settingsPath, "utf8")).server_selector_v2,
          enabled,
        );
      }
    } finally {
      h.cleanup();
    }
  });

  it("keeps the environment override above a legacy preference", async () => {
    const h = loadNavigationHarness({
      isPackaged: true,
      env: { OMNIGENT_SERVER_SELECTOR_V2: "1" },
    });
    try {
      fs.writeFileSync(h.settingsPath, JSON.stringify({ server_selector_v2: false }));
      await h.api.loadSetupPage(h.win);
      assert.equal(h.calls.loadFile[0][0], h.api.SERVER_SELECTOR_V2_PAGE);
    } finally {
      h.cleanup();
    }
  });
});

describe("navigation fallback wiring (src/main.js)", () => {
  it("boots a saved Databricks API URL on the UI mount without losing URL state", () => {
    const saved = "https://workspace.cloud.databricks.com/api/2.0/omnigent/?o=123#conversation";
    const harness = loadNavigationHarness({
      savedServerUrl: saved,
      registerFallbacks: false,
    });

    harness.api.createWindow();

    assert.equal(
      harness.calls.loadURL[0][0],
      "https://workspace.cloud.databricks.com/omnigent?o=123#conversation",
    );
    harness.cleanup();
  });

  it("registers navigation fallbacks when createWindow builds a window", async () => {
    const harness = loadNavigationHarness({ registerFallbacks: false });

    const win = harness.api.createWindow("https://host.example/ml/omnigents");
    harness.emit("did-navigate", "https://host.example/ml/omnigents/", 503, "Unavailable");
    // loadSetupPage defers its navigation a tick (see main.js loadSetupPage).
    await new Promise((resolve) => {
      setTimeout(resolve, 0);
    });

    assert.equal(win, harness.win);
    assert.equal(harness.hasListener("did-fail-load"), true);
    assert.equal(harness.hasListener("did-navigate"), true);
    assert.equal(harness.calls.loadFile.length, 1);
    assert.equal(harness.calls.loadFile[0][0], harness.api.SETUP_PAGE);
    harness.cleanup();
  });
});

describe("a page objecting to leaving (src/main.js)", () => {
  for (const [button, choice, left] of [
    ["Leave", 0, true],
    ["Stay", 1, false],
  ]) {
    it(`asks the user, and ${left ? "leaves" : "stays"} on ${button}`, (t) => {
      const harness = loadNavigationHarness({ registerFallbacks: false });
      t.after(harness.cleanup);
      const asked = [];
      harness.electron.dialog.showMessageBoxSync = (parent, options) => {
        // Spread: main's arrays are from its own context.
        asked.push({ parent, buttons: [...options.buttons], detail: options.detail });
        return choice;
      };
      harness.api.createWindow("https://host.example/ml/omnigents");
      let prevented = false;
      harness.webContents.emitWith("will-prevent-unload", {
        preventDefault: () => (prevented = true),
      });
      assert.deepEqual(asked, [
        {
          parent: harness.win,
          buttons: ["Leave", "Stay"],
          detail: "Changes you made may not be saved.",
        },
      ]);
      assert.equal(prevented, left, "preventDefault lets the unload go ahead");
    });
  }

  it("leaves without asking once the app is quitting, its cleanup already under way", (t) => {
    const harness = loadNavigationHarness({ registerFallbacks: false });
    t.after(harness.cleanup);
    let asked = 0;
    harness.electron.dialog.showMessageBoxSync = () => {
      asked += 1;
      return 1;
    };
    harness.api.createWindow("https://host.example/ml/omnigents");
    harness.api.quitStarted();
    let prevented = false;
    harness.webContents.emitWith("will-prevent-unload", {
      preventDefault: () => (prevented = true),
    });
    assert.equal(asked, 0);
    assert.equal(prevented, true);
  });
});

describe("browser view detach on main-frame navigation (src/main.js)", () => {
  it("detaches the embedded browser view when the shell commits a new document", () => {
    // Regression: the session-expiry watcher reloads the window onto the
    // workspace sign-in page. That navigation tears down the SPA renderer
    // WITHOUT BrowserPane's unmount detach, so nothing detached the native
    // WebContentsView — it kept painting over the sign-in page, and over the
    // SPA after signing back in.
    const harness = loadNavigationHarness({ registerFallbacks: false });
    harness.api.createWindow("https://host.example/ml/omnigents");

    harness.setUrl("https://host.example/login.html?next_url=%2Fml%2Fomnigents");
    harness.emit(
      "did-navigate",
      "https://host.example/login.html?next_url=%2Fml%2Fomnigents",
      200,
      "OK",
    );

    assert.deepEqual(harness.browserRegistryCalls.setActive, [null]);
    harness.cleanup();
  });

  it("detaches again when the user signs back in (each committed document)", () => {
    const harness = loadNavigationHarness({ registerFallbacks: false });
    harness.api.createWindow("https://host.example/ml/omnigents");

    harness.setUrl("https://host.example/login.html");
    harness.emit("did-navigate", "https://host.example/login.html", 200, "OK");
    harness.setUrl("https://host.example/ml/omnigents");
    harness.emit("did-navigate", "https://host.example/ml/omnigents", 200, "OK");

    // One detach per committed main-frame document: the login page and the
    // re-signed-in SPA. A re-mounted BrowserPane re-attaches via
    // browser-set-active, so detaching on the SPA commit is safe.
    assert.deepEqual(harness.browserRegistryCalls.setActive, [null, null]);
    harness.cleanup();
  });

  it("withdraws modifier-click tab support when the shell starts a new document", () => {
    const harness = loadNavigationHarness({ registerFallbacks: false });
    harness.api.createWindow("https://host.example/ml/omnigents");

    harness.emit("did-start-navigation", "https://host.example/ml/omnigents#c/1", true, true);
    harness.emit("did-start-navigation", "https://frame.example/", false, false);
    assert.deepEqual(harness.browserRegistryCalls.setOpenTabSupported, []);

    harness.emit("did-start-navigation", "https://host.example/login.html", false, true);
    assert.deepEqual(harness.browserRegistryCalls.setOpenTabSupported, [false]);
    harness.cleanup();
  });

  const HOST_URL = "https://host.example/ml/omnigents";
  const reload = (h) => h.emit("did-start-navigation", HOST_URL, false, true);
  const chord = (key) => ({ key, metaKey: true, ctrlKey: false, altKey: false, shiftKey: false });
  // The outgoing renderer can still send its list while the window loads the next document.
  const updateMidReload = (h, registry) => (reload(h), registry.setForwardedChords([chord("j")]));
  // Each case ends with the keys the window still takes from the page: none, its first list,
  // or the list it sent mid-reload.
  for (const [scenario, navigate, forwardedKeys] of [
    [
      "an update mid-reload, then a new document",
      (h, registry) => (updateMidReload(h, registry), h.emit("did-navigate")),
      [],
    ],
    [
      "an update mid-reload, then an error page",
      (h, registry) => (
        updateMidReload(h, registry),
        h.emit("did-fail-load", -105, "", HOST_URL, true)
      ),
      [],
    ],
    [
      "an update mid-reload, then a cancelled reload",
      (h, registry) => (
        updateMidReload(h, registry),
        h.emit("did-fail-load", -3, "", HOST_URL, true),
        h.emit("did-stop-loading")
      ),
      ["j"],
    ],
    ["a reload into a bundle that never asks", (h) => (reload(h), h.emit("did-navigate")), []],
    [
      "an error page replacing the shell",
      (h) => (reload(h), h.emit("did-fail-load", -105, "", HOST_URL, true)),
      [],
    ],
    ["a crashed renderer", (h) => h.emit("render-process-gone", {}, { reason: "crashed" }), []],
    [
      "a cancelled reload",
      (h) => (
        reload(h),
        h.emit("did-fail-load", -3, "", HOST_URL, true),
        h.emit("did-stop-loading")
      ),
      ["k"],
    ],
    [
      "a reload that stopped without a new document",
      (h) => (reload(h), h.emit("did-stop-loading")),
      ["k"],
    ],
    [
      "an in-page or subframe navigation",
      (h) => (
        h.emit("did-start-navigation", `${HOST_URL}#c/1`, true, true),
        h.emit("did-start-navigation", "https://frame.example/", false, false)
      ),
      ["k"],
    ],
  ]) {
    it(`${forwardedKeys.length ? "keeps forwarding keys" : "leaves a page its keys"} after ${scenario}`, () => {
      const h = loadNavigationHarness({ registerFallbacks: false, realBrowserRegistry: true });
      try {
        Object.assign(h.webContents, { focus() {} });
        h.electron.session.fromPartition = () => ({
          setPermissionRequestHandler() {},
          setPermissionCheckHandler() {},
          webRequest: { onBeforeRequest() {}, onBeforeSendHeaders() {}, onHeadersReceived() {} },
        });
        h.electron.createWebContentsView = () => {
          const wc = Object.assign(new EventEmitter(), {
            ipc: new EventEmitter(),
            setWindowOpenHandler() {},
            loadURL() {},
          });
          return { webContents: wc, setVisible() {}, setBounds() {}, getBounds: () => ({}) };
        };
        const registry = h.api.createBrowserRegistryForWindow(h.win);
        const page = registry.openOrNavigate("browser-tab:conv:t1", "https://page.example/").entry
          .view.webContents;
        const press = (key) => {
          let prevented = false;
          const before = h.calls.progress.length;
          page.emit(
            "before-input-event",
            { preventDefault: () => (prevented = true) },
            { type: "keyDown", key, code: `Key${key.toUpperCase()}`, meta: true },
          );
          const forwarded = h.calls.progress
            .slice(before)
            .filter(({ channel }) => channel === "browser-forwarded-input");
          return { prevented, forwarded: forwarded.length };
        };

        registry.setForwardedChords([chord("k")]);
        assert.deepEqual(press("k"), { prevented: true, forwarded: 1 });
        navigate(h, registry);
        // A finished load that follows never hands back keys a new document didn't ask for.
        h.emit("did-stop-loading");
        for (const key of ["k", "j"]) {
          const forwarded = forwardedKeys.includes(key);
          assert.deepEqual(
            press(key),
            { prevented: forwarded, forwarded: forwarded ? 1 : 0 },
            `⌘${key.toUpperCase()}`,
          );
        }
      } finally {
        h.cleanup();
      }
    });
  }
});

// Wiring guards for the window-open policy (src/popupPolicy.js decides,
// main.js enforces; policy behavior is unit-tested in popupPolicy.test.js).
// Losing any of these silently reopens the chromeless-credential-window
// hole the policy exists to close.
describe("window-open policy wiring (src/main.js)", () => {
  it("routes setWindowOpenHandler decisions through decideWindowOpen as live code", () => {
    assert.match(
      liveCode,
      /setWindowOpenHandler\(\s*\(\{\s*url,\s*disposition,\s*features(?:,\s*frameName)?\s*\}\)\s*=>\s*\{[\s\S]{0,500}decideWindowOpen\(/,
      [
        "src/main.js no longer passes window.open through decideWindowOpen. Either every",
        "popup is denied (OAuth sign-in breaks) or popups open without the",
        "pinned-opener/https/allowlist conditions. Restore the dispatch.",
      ].join(" "),
    );
  });

  it("attaches the no-op popup preload and sandbox to allowed popups", () => {
    assert.match(
      liveCode,
      /preload:\s*POPUP_PRELOAD[\s\S]{0,120}sandbox:\s*true/,
      [
        "Allowed popups no longer force preload: POPUP_PRELOAD + sandbox: true, so a child",
        "window can inherit the SHELL preload's IPC bridges while showing third-party",
        "sign-in pages. Restore both overrides (see popup_preload.js).",
      ].join(" "),
    );
  });

  it("hardens created popups via did-create-window → hardenOauthPopup as live code", () => {
    assert.match(
      liveCode,
      /did-create-window[\s\S]{0,120}hardenOauthPopup\(/,
      [
        "Allowed popups no longer run through hardenOauthPopup (host-stamped title, no",
        "popups-from-popups, localhost-trust registration). Re-add the wiring.",
      ].join(" "),
    );
  });
});

// Guards for the popup ↔ localhost-trust bridge. E2E-verified failure when
// lost: Okta FastPass queries the LNA permission from inside the popup,
// gets "denied" (a popup is not a shell window), and fails closed —
// blocking sign-in for every Okta-fronted provider.
describe("OAuth popup localhost trust wiring (src/main.js)", () => {
  it("registers popups in oauthPopups inside hardenOauthPopup as live code", () => {
    assert.match(
      liveCode,
      /function hardenOauthPopup\(child\)\s*\{[\s\S]{0,120}oauthPopups\.add\(child\)/,
      [
        "hardenOauthPopup no longer registers the popup in oauthPopups, so",
        "isCurrentPopupOrigin never matches and Okta FastPass fails closed inside every",
        "sign-in popup. Restore oauthPopups.add(child) + the closed → delete cleanup.",
      ].join(" "),
    );
  });

  it("extends isLocalhostTrustedOrigin to live popup pages as live code", () => {
    assert.match(
      liveCode,
      /function isLocalhostTrustedOrigin\(origin\)\s*\{[\s\S]{0,300}isCurrentPopupOrigin\(origin\)/,
      [
        "isLocalhostTrustedOrigin no longer consults isCurrentPopupOrigin, so popup IdP",
        "pages get a denied LNA answer and Okta FastPass fails closed. Restore the check.",
      ].join(" "),
    );
  });
});

// Guard for the COOP-strip wiring. E2E-verified failure when lost: a
// COOP: same-origin sign-in hop (slack.com) severs the popup's
// window.opener, so every FIRST sign-in through such a provider fails and
// only retries succeed.
describe("OAuth popup COOP-strip wiring (src/main.js)", () => {
  it("composes popupResponseHeadersHook into the localhost-CORS registration as live code", () => {
    assert.match(
      liveCode,
      /registerLocalhostCors\(\s*session\.defaultSession,\s*isLocalhostTrustedOrigin,\s*popupResponseHeadersHook,/,
      [
        "registerLocalhostAccess no longer passes popupResponseHeadersHook to",
        "registerLocalhostCors (which owns the session's single onHeadersReceived),",
        "so COOP-serving sign-in pages sever window.opener and first-time OAuth",
        "sign-ins fail. Restore the third argument.",
      ].join(" "),
    );
  });

  it("scopes the strip to main-frame responses of tracked popups", () => {
    assert.match(
      liveCode,
      /function popupResponseHeadersHook\(details\)\s*\{[\s\S]{0,200}resourceType[\s\S]{0,240}isOauthPopupWebContentsId\(/,
      [
        "popupResponseHeadersHook lost its mainFrame/tracked-popup scoping — stripping",
        "COOP anywhere else disables a real isolation protection on ordinary browsing.",
        "Restore the resourceType + isOauthPopupWebContentsId guards.",
      ].join(" "),
    );
  });
});

describe("recent-server startup wiring (src/main.js)", () => {
  it("backfills a saved server only after its cold load succeeds", () => {
    assert.match(
      liveCode,
      /loadServerUrl\(win,\s*serverUrl,\s*undefined,\s*\{\s*loadUrl:\s*destination\s*\}\)\s*\.then\(\(\)\s*=>\s*\{\s*if\s*\(!ephemeral\s*&&\s*!explicit\s*&&\s*serverUrl\)[\s\S]{0,200}rememberRecentServer\(settings,\s*serverUrl\)/,
      [
        "createWindow no longer backfills a successfully loaded saved server into",
        "recent_servers. Existing installs can have server_url without recent_servers,",
        "so the setup page would show no recents after leaving that server. Keep the",
        "backfill after loadServerUrl resolves, gated away from ephemeral windows and",
        "explicit target URLs (which may include a conversation path).",
      ].join(" "),
    );
  });

  it("normalizes persisted targets and excludes managed origins from setup recents", () => {
    const h = loadNavigationHarness({ managedServers: ["https://managed.example.com/"] });
    try {
      h.api.registerIpc();
      fs.writeFileSync(
        h.settingsPath,
        JSON.stringify({
          recent_servers: [
            "https://host.example/omnigent",
            "https://host.example/",
            "https://managed.example.com/omnigent",
          ],
        }),
      );
      const recents = h.ipc.get("omnigent:get-recent-servers")({
        sender: h.webContents,
        senderFrame: { url: `file://${h.api.SETUP_PAGE}` },
      });
      // JSON round trip: the handler's arrays come from the harness's VM realm.
      assert.deepEqual(JSON.parse(JSON.stringify(recents)), ["https://host.example/"]);
    } finally {
      h.cleanup();
    }
  });

  it("counts managed presets toward the setup page's returning-user signal", () => {
    // Raw recents, NOT managed-excluded: a preset-only history is still returning.
    assert.match(
      liveCode,
      /ipcMain\.handle\("omnigent:get-setup-capabilities"[\s\S]{0,400}connectedBefore:\s*normalizeRecentServers\(loadSettings\(\)\.recent_servers\)\.length > 0/,
    );
  });

  it("reports the local server as running only when start-local would reuse it", () => {
    assert.match(
      liveCode,
      /ipcMain\.handle\("omnigent:get-cli-status"[\s\S]{0,300}Promise\.all\(\[[\s\S]{0,120}omnigentCli\.localServerRunningForSetup\(resolvedCliPath\(\)\),[\s\S]{0,600}localServerRunning,/,
    );
  });
});

// Guard for the deep-link path join in createWindow. A basename-less SPA path
// (/c/<id>) lives UNDER the server's workspace mount (/omnigent), so it
// must be string-concatenated (resolveServerPath) — NOT resolved with
// `new URL(path, serverUrl)`, which would anchor against the ORIGIN and drop
// the mount, opening the wrong URL for every workspace deep link. This catches
// a "simplification" the behavior tests can't (createWindow isn't unit-tested).
describe("deep-link path join wiring (src/main.js)", () => {
  it("joins opts.path onto opts.serverUrl via resolveServerPath as live code", () => {
    assert.match(
      liveCode,
      /resolveServerPath\(serverUrl, opts\.path\)/,
      [
        "createWindow no longer joins opts.path onto opts.serverUrl via",
        "resolveServerPath. A deep link to a workspace server (origin + /omnigent",
        "mount) would lose the mount and 404. Restore the mount-aware join (see",
        "resolveServerPath); do not replace it with `new URL(path, serverUrl)`.",
      ].join(" "),
    );
  });

  it("stores the clean serverUrl (no conversation path) separately from loadUrl", () => {
    // The window's server IDENTITY (for `omnigent host --server` etc.) must not
    // carry the /c/<id> path. Guard that createWindow sets `serverUrl: serverUrl`
    // (the clean value), not `serverUrl: destination`/`loadUrl`.
    assert.match(
      liveCode,
      /serverUrl:\s*destination\s*\?\s*serverUrl\s*:\s*null/,
      [
        "createWindow no longer stores the clean serverUrl as the window's server",
        "identity — it must keep the /c/<id> path out of `omnigent host --server`.",
        "Restore `serverUrl: destination ? serverUrl : null` in the windows.set call.",
      ].join(" "),
    );
  });
});

// Guards for the deep-link INGESTION + ORCHESTRATION wiring. The pure
// decision logic is unit-tested in deepLink.test.js; these guard that main.js
// still wires the OS entry points (open-url / second-instance / argv), the
// serialized queue, the protocol registration, and the orchestrator — the
// half no behavior test can see. Losing any silently reopens the readiness
// race (macOS open-url before whenReady) or the single-instance funnel.
describe("CLI deep-link handoff", () => {
  for (const accepted of [true, false]) {
    it(`navigates only after accepting the CLI request (${accepted})`, async () => {
      const acknowledgments = [];
      const h = loadNavigationHarness({
        serverUrl: "http://localhost:6767/",
        deepLinks: {
          ...require("../src/deepLink"),
          acceptCliDeepLink: async (raw) => {
            acknowledgments.push(raw);
            return accepted;
          },
        },
      });
      const url = "omnigent://localhost:6767/";
      await h.api.handleDeepLink(url);
      assert.deepEqual(acknowledgments, [url]);
      assert.deepEqual(
        h.calls.progress.filter(({ channel }) => channel === "omnigent:open-path"),
        accepted ? [{ channel: "omnigent:open-path", data: "/" }] : [],
      );
      assert.deepEqual(h.calls.loadURL, []);
      h.api.disposeAuth();
    });
  }
});

describe("browser conversation handoff", () => {
  it("trusts only servers the app is connected to, and queues what the listener accepts", async () => {
    let options;
    const h = loadNavigationHarness({
      serverUrl: "http://localhost:6767/",
      savedServerUrl: "https://saved.example.com/omnigent",
      desktopOpenServer: async (given) => {
        options = given;
        return { port: 28417, close: async () => {} };
      },
    });

    await h.api.startDesktopOpenListener();

    // The window's current server, and one saved from an earlier connection.
    assert.equal(options.isKnownOrigin("http://localhost:6767"), true);
    assert.equal(options.isKnownOrigin("https://saved.example.com"), true);
    assert.equal(await options.isKnownOrigin("https://attacker.example"), false);
    assert.equal(
      await options.serverOriginFor("http://localhost:6767", undefined),
      "http://localhost:6767",
    );
    h.api.disposeAuth();
  });

  // Wiring only: the listener and the Databricks-host rule are stand-ins here, and are
  // tested for real in desktopOpenServer.test.js and url.test.js.
  it("takes a page on an account's shared host to the connected workspace its address names", async (t) => {
    const front = "https://front.cloud.example";
    const first = "https://workspace-1.cloud.example";
    const second = "https://workspace-2.cloud.example";
    const configs = {
      [front]: { host_type: "unified", account_id: "account-a" },
      [first]: { host_type: "workspace", account_id: "account-a", workspace_id: "111" },
      [second]: { host_type: "workspace", account_id: "account-a", workspace_id: "222" },
      // A shared host of an account the app has no workspace of.
      "https://other.cloud.example": { host_type: "unified", account_id: "account-b" },
    };
    const asked = [];
    const originalFetch = globalThis.fetch;
    globalThis.fetch = async (url) => {
      asked.push(String(url));
      const config = configs[new URL(url).origin];
      return new Response(JSON.stringify(config ?? {}), { status: config ? 200 : 404 });
    };
    t.after(() => {
      globalThis.fetch = originalFetch;
    });
    let options;
    const h = loadNavigationHarness({
      // One workspace has a window open; the other is only saved from an earlier connection.
      serverUrl: `${first}/omnigent`,
      savedServerUrl: `${second}/omnigent`,
      isDatabricksHost: (origin) => /^https:\/\/[a-z0-9-]+\.cloud\.example$/.test(origin),
      desktopOpenServer: async (given) => {
        options = given;
        return { port: 28417, close: async () => {} };
      },
    });
    t.after(() => h.api.disposeAuth());
    await h.api.startDesktopOpenListener();

    assert.equal(await options.isKnownOrigin(front), true);
    assert.equal(await options.serverOriginFor(front, `${front}/ml/c/abc?o=222`), second);
    assert.equal(await options.serverOriginFor(front, `${front}/ml/c/abc?o=111`), first);
    // The page names no workspace, or one the app isn't connected to.
    for (const pageUrl of [undefined, `${front}/?o=333`]) {
      // oxlint-disable-next-line no-await-in-loop -- one address at a time
      assert.equal(await options.serverOriginFor(front, pageUrl), null, String(pageUrl));
    }
    // Another account's shared host, and a host the Databricks-host rule turns away, unasked.
    assert.equal(await options.isKnownOrigin("https://other.cloud.example"), false);
    assert.equal(await options.isKnownOrigin("https://front.elsewhere.example"), false);
    assert.equal(
      asked.some((url) => url.includes("elsewhere.example")),
      false,
    );
  });

  /** Start the listener with a short wait, and return what it hands to `openLink`. */
  async function handoffListener(t, harnessOptions = {}) {
    let options;
    const h = loadNavigationHarness({
      serverUrl: "http://localhost:6767/",
      deepLinks: { ...require("../src/deepLink"), acceptCliDeepLink: async () => true },
      desktopOpenServer: async (given) => {
        options = given;
        return { port: 28417, close: async () => {} };
      },
      ...harnessOptions,
    });
    t.after(() => h.api.disposeAuth());
    h.electron.app.isReady = () => true;
    h.api.registerIpc();
    h.api.setBrowserHandoffTimeoutMs(300);
    await h.api.startDesktopOpenListener();
    return { h, openLink: options.openLink };
  }

  /** The window's page, at `url`, reports the conversation it has loaded (null for none). */
  function pageReports(h, url, conversationId) {
    h.webContents.getURL = () => url;
    h.ipc.get("omnigent:conversation-shown")(
      { sender: h.webContents, senderFrame: { url } },
      conversationId,
    );
  }

  it("reports success only once the page says it has loaded the conversation", async (t) => {
    const { h, openLink } = await handoffListener(t);
    const opening = openLink("omnigent://localhost:6767/c/conv_abc");
    let settled = false;
    void opening.then(() => (settled = true));

    // On the conversation's address, signed in or not: that alone is not success.
    h.webContents.getURL = () => "http://localhost:6767/c/conv_abc";
    await new Promise((resolve) => {
      setTimeout(resolve, 150);
    });
    assert.equal(settled, false);

    pageReports(h, "http://localhost:6767/c/conv_abc", "conv_abc");
    assert.equal(await opening, true);
    assert.deepEqual(
      h.calls.progress.filter(({ channel }) => channel === "omnigent:open-path"),
      [{ channel: "omnigent:open-path", data: "/c/conv_abc" }],
    );
  });

  it("reports failure when the page never loads the conversation", async (t) => {
    const { h, openLink } = await handoffListener(t);
    const link = "omnigent://localhost:6767/c/conv_abc";

    // A signed-out page sits on the conversation's address, then goes to sign-in.
    h.webContents.getURL = () => "http://localhost:6767/c/conv_abc";
    const signedOut = openLink(link);
    h.webContents.getURL = () => "http://localhost:6767/login?next=/c/conv_abc";
    assert.equal(await signedOut, false);

    // Another conversation's report, or a page too old to report, is not this one.
    pageReports(h, "http://localhost:6767/c/conv_other", "conv_other");
    assert.equal(await openLink(link), false);
    // A report from a frame of another origin is ignored.
    h.webContents.getURL = () => "http://localhost:6767/c/conv_abc";
    h.ipc.get("omnigent:conversation-shown")(
      { sender: h.webContents, senderFrame: { url: "https://attacker.example/" } },
      "conv_abc",
    );
    assert.equal(await openLink(link), false);
    assert.equal(await openLink("not a link"), false);
  });

  it("forgets what a page reported once the window loads a new document", async (t) => {
    const { h, openLink } = await handoffListener(t);
    h.api.registerConversationShownReset(h.win);
    pageReports(h, "http://localhost:6767/c/conv_abc", "conv_abc");
    assert.equal(await openLink("omnigent://localhost:6767/c/conv_abc"), true);

    // A reload that succeeds: the window stays on its server, with nothing shown yet.
    h.emit("did-navigate", "http://localhost:6767/c/conv_abc", 200, "OK");

    const state = h.api.windows.get(h.win);
    assert.equal(state.origin, "http://localhost:6767");
    assert.equal(state.shownConversationId, null);
    assert.equal(await openLink("omnigent://localhost:6767/c/conv_abc"), false);
  });
});

/** Lets the harness window act as the panel the shell builds; returns its visible state. */
function asPanelWindow(h) {
  const panel = { visible: false, destroyed: false };
  Object.assign(h.win, {
    setAlwaysOnTop() {},
    setVisibleOnAllWorkspaces() {},
    setBounds() {},
    getBounds: () => ({ x: 0, y: 0, width: 620, height: 360 }),
    setOpacity() {},
    moveTop() {},
    showInactive: () => (panel.visible = true),
    isVisible: () => panel.visible,
    hide: () => (panel.visible = false),
    isDestroyed: () => panel.destroyed,
    destroy() {
      panel.destroyed = true;
      h.emitWindow("closed");
    },
  });
  Object.assign(h.webContents, { isCrashed: () => false, focus() {}, isDestroyed: () => false });
  const display = { id: 1, workArea: { x: 0, y: 0, width: 1440, height: 900 } };
  Object.assign(h.electron.screen, {
    getAllDisplays: () => [display],
    getCursorScreenPoint: () => ({ x: 10, y: 10 }),
    getDisplayNearestPoint: () => display,
  });
  h.electron.systemPreferences.getAnimationSettings = () => ({ prefersReducedMotion: true });
  return panel;
}

describe("floating panel wiring", () => {
  const chord = "CommandOrControl+Shift+Space";
  const serverUrl = "https://host.example/ml/omnigents";
  /** The page's announcement, from its top frame unless `subframe` says otherwise. */
  const announce = (h, version, { url = h.webContents.getURL(), subframe = false } = {}) => {
    const frame = { url };
    if (!subframe) h.webContents.mainFrame = frame;
    h.ipc.get("omnigent:floating-composer:announce")(
      { sender: h.webContents, senderFrame: frame },
      version,
    );
  };

  it("holds ⇧⌘Space only while a main window's page supports the panel", (t) => {
    const h = loadNavigationHarness({ platform: "darwin" });
    t.after(h.cleanup);
    h.api.registerIpc();
    announce(h, 2);
    announce(h, 1, { url: "https://evil.example/" });
    announce(h, 1, { subframe: true });
    assert.equal(h.calls.globalShortcuts, undefined);
    announce(h, 1);
    assert.deepEqual(h.calls.globalShortcuts, [["register", chord]]);
    // An in-page route change keeps it; a new document has to announce again once it commits.
    h.webContents.emitWith("did-navigate-in-page", {}, `${serverUrl}/c/abc`, true);
    assert.equal(h.calls.globalShortcuts.length, 1);
    h.webContents.emitWith("did-navigate", {}, `${serverUrl}/`);
    assert.deepEqual(h.calls.globalShortcuts, [
      ["register", chord],
      ["unregister", chord],
    ]);
    // Holding the default chord writes nothing to settings.json.
    const saved = fs.existsSync(h.settingsPath) ? fs.readFileSync(h.settingsPath, "utf8") : "";
    assert.doesNotMatch(saved, /floating_composer/);
  });

  for (const [what, page] of [
    ["another server on the same origin", "https://host.example/other/"],
    ["the server's sign-in page", `${serverUrl}/login`],
  ]) {
    it(`takes no announcement from a window showing ${what}`, (t) => {
      const h = loadNavigationHarness({ platform: "darwin" });
      t.after(h.cleanup);
      h.api.registerIpc();
      h.setUrl(page);
      announce(h, 1);
      assert.equal(h.calls.globalShortcuts, undefined);
    });
  }

  it("lets go of ⇧⌘Space when the supporting page's renderer goes away", (t) => {
    const h = loadNavigationHarness({ platform: "darwin" });
    t.after(h.cleanup);
    h.api.registerIpc();
    announce(h, 1);
    h.webContents.emitWith("render-process-gone", {}, { reason: "crashed" });
    assert.deepEqual(h.calls.globalShortcuts, [
      ["register", chord],
      ["unregister", chord],
    ]);
  });

  it("retries a failed saved show shortcut when Settings opens, and proposes a free chord meanwhile", (t) => {
    const refusedChords = ["Alt+Space"];
    const h = loadNavigationHarness({ platform: "linux", refusedChords });
    t.after(h.cleanup);
    h.api.registerIpc();
    const event = { sender: h.webContents, senderFrame: { url: h.webContents.getURL() } };
    const getShortcut = h.ipc.get("omnigent:get-global-shortcut");
    // Never turned on: Settings reads it without registering anything.
    assert.deepEqual(getShortcut(event), { enabled: false, accelerator: "Alt+Space" });
    assert.equal(h.calls.globalShortcuts, undefined);

    fs.writeFileSync(
      h.settingsPath,
      JSON.stringify({ global_shortcut: { enabled: true, accelerator: "Alt+Space" } }),
    );
    assert.deepEqual(getShortcut(event), {
      enabled: true,
      accelerator: "Alt+Space",
      error: "Alt+Space isn't working. Another app may be using it.",
      suggestion: "Control+Alt+Shift+Space",
    });
    refusedChords.length = 0;
    assert.deepEqual(getShortcut(event), { enabled: true, accelerator: "Alt+Space" });
    assert.deepEqual(h.calls.globalShortcuts.at(-1), ["register", "Alt+Space"]);
  });

  it("holds nothing off macOS, and says the panel isn't available there", (t) => {
    const h = loadNavigationHarness({ platform: "linux" });
    t.after(h.cleanup);
    h.api.registerIpc();
    announce(h, 1);
    assert.equal(h.calls.globalShortcuts, undefined);
    const event = { sender: h.webContents, senderFrame: { url: h.webContents.getURL() } };
    assert.equal(h.ipc.get("omnigent:get-desktop-features")(event).floatingComposer, false);
    assert.equal(h.ipc.get("omnigent:get-desktop-features")(event).floatingComposerShortcut, false);
  });

  it("Find does nothing while a panel has focus, instead of searching the window behind", async (t) => {
    const h = loadNavigationHarness({ platform: "darwin" });
    t.after(h.cleanup);
    // No find in either page has claimed the key.
    const notClaimed = { executeJavaScript: async () => false };
    h.webContents.executeJavaScript = notClaimed.executeJavaScript;
    const panel = {
      isDestroyed: () => false,
      getParentWindow: () => null,
      webContents: notClaimed,
    };
    h.api.windows.set(panel, { origin: "https://host.example", role: "panel" });
    h.api.buildMenu();
    const find = h.calls.appMenu.getMenuItemById("find");
    h.electron.BrowserWindow.getFocusedWindow = () => panel;
    await find.click();
    assert.equal(h.findBars.length, 0);
    h.electron.BrowserWindow.getFocusedWindow = () => h.win;
    await find.click();
    assert.equal(h.findBars.length, 1);
  });

  it("opens a page in a main window only when the panel asks", async (t) => {
    const h = loadNavigationHarness();
    t.after(h.cleanup);
    h.api.registerIpc();
    const open = h.ipc.get("omnigent:floating-composer:open-in-main-window");
    const event = { sender: h.webContents, senderFrame: { url: h.webContents.getURL() } };
    assert.deepEqual({ ...(await open(event, "/c/abc")) }, { ok: false, error: "not-composer" });
    assert.equal(
      h.calls.progress.some(({ channel }) => channel === "omnigent:open-path"),
      false,
    );
  });

  /** Turns the harness window into its server's panel, opened as ⇧⌘Space would. */
  function openPanel(h, { ready = true } = {}) {
    const panel = asPanelWindow(h);
    h.api.floatingComposer().show(serverUrl);
    // Its page has loaded and rendered the composer.
    if (ready) h.api.floatingComposer().markReady(h.win);
    return panel;
  }

  it("shows the panel once its own top document on its panel page says it's ready", (t) => {
    const h = loadNavigationHarness({ platform: "darwin" });
    t.after(h.cleanup);
    h.api.registerIpc();
    const main = addMain(h);
    const steals = [];
    h.electron.app.focus = (options) => steals.push(options);
    let shown = 0;
    h.win.show = () => (shown += 1);
    const panel = openPanel(h, { ready: false });
    assert.equal(panel.visible, false, "its page is still loading");
    const ready = (frame, { mainFrame = frame, sender = h.webContents } = {}) => {
      sender.mainFrame = mainFrame;
      h.ipc.get("omnigent:floating-composer:ready")({ sender, senderFrame: frame });
    };
    h.setUrl(`${serverUrl}/compose/floating`);
    ready({ url: h.webContents.getURL() }, { mainFrame: { url: "top" } });
    assert.equal(panel.visible, false, "a subframe can't speak for the panel");
    ready({ url: main.url }, { sender: main.webContents });
    assert.equal(panel.visible, false, "nor can a main window");
    ready({ url: "https://evil.example/compose/floating" });
    assert.equal(panel.visible, false, "nor a page from another origin");
    h.setUrl(`${serverUrl}/`);
    ready({ url: h.webContents.getURL() });
    assert.equal(panel.visible, false, "nor a page that left the panel route");
    h.setUrl(`${serverUrl}/compose/floating`);
    ready({ url: h.webContents.getURL() });
    assert.equal(panel.visible, true);
    // It came on screen without activating the app or raising the main window.
    assert.equal(shown, 0, "show() orders a window front with the app");
    assert.deepEqual(steals, []);
    assert.equal(main.focused, 0);
  });

  /** A main window of the panel's server, beside it, whose page is at `url`. */
  function addMain(h, { url = `${serverUrl}/`, minimized = false } = {}) {
    const main = {
      url,
      sent: [],
      focused: 0,
      restored: 0,
      isDestroyed: () => false,
      isMinimized: () => minimized,
      getPosition: () => [200, 200],
      restore: () => (main.restored += 1),
      show: () => {},
      focus: () => (main.focused += 1),
      webContents: Object.assign(new EventEmitter(), {
        id: 9 + h.api.windows.size,
        getURL: () => main.url,
        send: (channel, data) => main.sent.push([channel, data]),
      }),
    };
    h.api.windows.set(main, { origin: "https://host.example", serverUrl, role: "main" });
    const fromWebContents = h.electron.BrowserWindow.fromWebContents;
    h.electron.BrowserWindow.fromWebContents = (sender) =>
      sender === main.webContents ? main : fromWebContents(sender);
    return main;
  }
  const fromPanel = (h) => ({
    sender: h.webContents,
    senderFrame: { url: h.webContents.getURL() },
  });
  /**
   * The harness window as the panel, beside a separate main window of its server that announces
   * support, on mocked timers.
   */
  function preloadScenario(t, { platform = "darwin" } = {}) {
    t.mock.timers.enable({ apis: ["setTimeout"] });
    const h = loadNavigationHarness({ platform });
    t.after(h.cleanup);
    h.api.registerIpc();
    const panel = asPanelWindow(h);
    h.api.windows.get(h.win).role = "panel";
    h.setUrl(`${serverUrl}/compose/floating`);
    const main = addMain(h);
    const announceFromMain = () => {
      const frame = { url: main.url };
      main.webContents.mainFrame = frame;
      h.ipc.get("omnigent:floating-composer:announce")(
        { sender: main.webContents, senderFrame: frame },
        1,
      );
    };
    const built = () => (h.calls.windowOptions ?? []).filter((o) => o.type === "panel").length;
    return { h, panel, main, announceFromMain, built };
  }

  it("builds the panel hidden once the app is quiet after a page can render it", (t) => {
    const { panel, announceFromMain, built } = preloadScenario(t);
    announceFromMain();
    t.mock.timers.tick(2999);
    assert.equal(built(), 0);
    t.mock.timers.tick(1);
    assert.equal(built(), 1);
    assert.equal(panel.visible, false, "built out of sight");
  });

  it("builds nothing ahead while the user has turned the shortcut off", (t) => {
    const { h, announceFromMain, built } = preloadScenario(t);
    fs.writeFileSync(
      h.settingsPath,
      JSON.stringify({ floating_composer_shortcut: { enabled: false, accelerator: chord } }),
    );
    announceFromMain();
    t.mock.timers.tick(3000);
    assert.equal(built(), 0);
  });

  it("builds nothing ahead off macOS", (t) => {
    const { announceFromMain, built } = preloadScenario(t, { platform: "linux" });
    announceFromMain();
    t.mock.timers.tick(3000);
    assert.equal(built(), 0);
  });

  it("an early ⇧⌘Space builds the panel itself and calls off the build ahead", (t) => {
    const { h, announceFromMain, built } = preloadScenario(t);
    announceFromMain();
    t.mock.timers.tick(1000);
    h.calls.presses.get(chord)();
    assert.equal(built(), 1);
    // A build ahead still pending would build the panel again once this one is gone.
    h.api.floatingComposer().close(h.win);
    t.mock.timers.tick(3000);
    assert.equal(built(), 1);
  });

  it("a crashed panel built ahead isn't rebuilt until ⇧⌘Space", (t) => {
    const { h, announceFromMain, built } = preloadScenario(t);
    announceFromMain();
    t.mock.timers.tick(3000);
    assert.equal(built(), 1);
    h.api.floatingComposer().markReady(h.win);
    h.webContents.isCrashed = () => true;
    h.webContents.emitWith("render-process-gone", {}, { reason: "crashed" });
    t.mock.timers.tick(10_000);
    assert.equal(built(), 1);
    h.calls.presses.get(chord)();
    assert.equal(built(), 2);
  });

  it("lets a panel built ahead go 3 s after its server's latest revoke, unless it announces again", (t) => {
    const { panel, main, announceFromMain, built } = preloadScenario(t);
    announceFromMain();
    t.mock.timers.tick(3000);
    assert.equal(built(), 1);
    // A reload: the old document goes, the new one announces a second later.
    main.webContents.emit("did-navigate");
    t.mock.timers.tick(1000);
    announceFromMain();
    t.mock.timers.tick(3000);
    assert.equal(panel.destroyed, false, "the announcement called the release off");
    // Another reload, then the page goes again before its first release was due.
    main.webContents.emit("did-navigate");
    t.mock.timers.tick(1000);
    announceFromMain();
    t.mock.timers.tick(500);
    main.webContents.emit("did-navigate");
    t.mock.timers.tick(2999);
    assert.equal(panel.destroyed, false, "the wait restarts from the latest revoke");
    t.mock.timers.tick(1);
    assert.equal(panel.destroyed, true);
  });

  // Args: route, retired message slot (always null from the panel), launch note.
  const openFromPanel = async (h, routePath, launchMessage, launchNote) => ({
    ...(await h.ipc.get("omnigent:floating-composer:open-in-main-window")(
      fromPanel(h),
      routePath,
      launchMessage,
      launchNote,
    )),
  });

  for (const routePath of ["/c/abc", "/settings/import"]) {
    it(`opens ${routePath} in its server's main window, then hides the panel`, async (t) => {
      t.mock.timers.enable({ apis: ["setTimeout"] });
      const h = loadNavigationHarness({ platform: "darwin" });
      t.after(h.cleanup);
      h.api.registerIpc();
      let hides = 0;
      h.electron.app.hide = () => (hides += 1);
      const steals = [];
      h.electron.app.focus = (options) => steals.push(options);
      // Opened over another app.
      const panel = openPanel(h);
      const main = addMain(h, { minimized: true });
      assert.equal(panel.visible, true);
      assert.deepEqual(await openFromPanel(h, routePath), { ok: true });
      assert.deepEqual(main.sent, [["omnigent:open-path", routePath]]);
      // What the panel launched or links to comes forward, restored, over the app in front.
      assert.equal(main.focused, 1);
      assert.equal(main.restored, 1);
      assert.equal(steals.length, 1);
      assert.equal(steals[0].steal, true);
      assert.equal(panel.visible, false);
      // Putting the panel away now, at once or a tick later, hides nothing.
      h.ipc.get("omnigent:floating-composer:dismiss")(fromPanel(h));
      t.mock.timers.tick(0);
      h.ipc.get("omnigent:floating-composer:dismiss")(fromPanel(h));
      t.mock.timers.tick(0);
      assert.equal(hides, 0);
      assert.equal(main.focused, 1);
    });
  }

  it("keeps the panel up for a path it may not open", async (t) => {
    const h = loadNavigationHarness({ platform: "darwin" });
    t.after(h.cleanup);
    h.api.registerIpc();
    const panel = openPanel(h);
    const main = addMain(h);
    assert.deepEqual(await openFromPanel(h, "/settings/account"), {
      ok: false,
      error: "bad-path",
    });
    assert.deepEqual(main.sent, []);
    assert.equal(panel.visible, true);
  });

  for (const [what, url] of [
    ["its sign-in page", `${serverUrl}/login`],
    ["another server's page on its origin", "https://host.example/other/c/abc"],
    ["an external sign-in page", "https://login.example/sso"],
  ]) {
    it(`opens a new window when the server's only main window shows ${what}`, async (t) => {
      const h = loadNavigationHarness({ platform: "darwin" });
      t.after(h.cleanup);
      h.api.registerIpc();
      openPanel(h);
      const main = addMain(h, { url });
      const built = h.calls.windowOptions.length;
      assert.deepEqual(await openFromPanel(h, "/c/abc"), { ok: true });
      assert.deepEqual(main.sent, []);
      assert.equal(h.calls.windowOptions.length, built + 1);
      // The new window is the panel's server, opened at the session.
      await new Promise((resolve) => {
        setTimeout(resolve, 10);
      });
      assert.equal(h.calls.loadURL.at(-1)[0], `${serverUrl}/c/abc`);
    });
  }

  it("keeps the panel up while the window that would take the route is still connecting", async (t) => {
    const h = loadNavigationHarness({ platform: "darwin" });
    t.after(h.cleanup);
    h.api.registerIpc();
    const panel = openPanel(h);
    const main = addMain(h);
    h.api.beginConnectionAttempt(main);
    assert.deepEqual(await openFromPanel(h, "/c/abc"), { ok: false, error: "window-loading" });
    assert.deepEqual(main.sent, []);
    assert.equal(panel.visible, true);
  });

  /** A main window's top document, announced as able to show the panel. */
  const announceMain = (h, main) => {
    const frame = { url: main.url };
    main.webContents.mainFrame = frame;
    const event = { sender: main.webContents, senderFrame: frame };
    h.ipc.get("omnigent:floating-composer:announce")(event, 1);
    return event;
  };
  /** The same document, also subscribed to launch notes. */
  const subscribeMain = (h, main) => {
    const event = announceMain(h, main);
    h.ipc.get("omnigent:floating-composer:launch-notes")(event, true);
    return event;
  };
  const STABLE_ID = "e".repeat(32);
  const launchNote = (overrides = {}) => ({
    sessionId: "abc",
    stableId: STABLE_ID,
    text: "Fix the build",
    files: [],
    ...overrides,
  });
  /** The launch-note events a main window was sent, in order. */
  const notesTo = (main) =>
    main.sent
      .filter(([channel]) => channel === "omnigent:floating-composer:launch-note")
      .map(([, event]) => event);
  const expiredLines = (log) =>
    log.mock.calls.filter(({ arguments: [line] }) => String(line).includes("launch note expired"));

  it("sends a subscribed window the launch's note, then the route, in that order", async (t) => {
    const h = loadNavigationHarness({ platform: "darwin" });
    t.after(h.cleanup);
    h.api.registerIpc();
    openPanel(h);
    const main = addMain(h);
    subscribeMain(h, main);

    assert.deepEqual(await openFromPanel(h, "/c/abc", null, launchNote()), { ok: true });
    assert.deepEqual(main.sent, [
      ["omnigent:floating-composer:launch-note", { kind: "show", note: launchNote() }],
      ["omnigent:open-path", "/c/abc"],
    ]);
  });

  it("routes an unsubscribed window at once, and sends its note when the page subscribes", async (t) => {
    t.mock.timers.enable({ apis: ["setTimeout"] });
    const h = loadNavigationHarness({ platform: "darwin" });
    t.after(h.cleanup);
    h.api.registerIpc();
    openPanel(h);
    const main = addMain(h);
    announceMain(h, main);

    assert.deepEqual(await openFromPanel(h, "/c/abc", null, launchNote()), { ok: true });
    assert.deepEqual(main.sent, [["omnigent:open-path", "/c/abc"]]);
    subscribeMain(h, main);
    assert.deepEqual(notesTo(main), [{ kind: "show", note: launchNote() }]);
  });

  it("queues the note for the window it opens, and sends it when that page subscribes", async (t) => {
    t.mock.timers.enable({ apis: ["setTimeout"] });
    const h = loadNavigationHarness({ platform: "darwin" });
    t.after(h.cleanup);
    h.api.registerIpc();
    openPanel(h);
    const built = h.calls.windowOptions.length;

    assert.deepEqual(await openFromPanel(h, "/c/abc", null, launchNote()), { ok: true });
    assert.equal(h.calls.windowOptions.length, built + 1);
    // The new window's page loads the session, announces, and subscribes: the queued note follows.
    const opened = [...h.api.windows.keys()].at(-1);
    const frame = { url: `${serverUrl}/c/abc` };
    opened.webContents.getURL = () => frame.url;
    opened.webContents.mainFrame = frame;
    opened.webContents.send = (channel, event) => (opened.sent ??= []).push([channel, event]);
    const fromWebContents = h.electron.BrowserWindow.fromWebContents;
    h.electron.BrowserWindow.fromWebContents = (sender) =>
      sender === opened.webContents ? opened : fromWebContents(sender);
    const event = { sender: opened.webContents, senderFrame: frame };
    h.ipc.get("omnigent:floating-composer:announce")(event, 1);
    h.ipc.get("omnigent:floating-composer:launch-notes")(event, true);
    assert.deepEqual(notesTo(opened), [{ kind: "show", note: launchNote() }]);
  });

  it("logs once when a note expires unsent, and never sends it afterwards", async (t) => {
    t.mock.timers.enable({ apis: ["setTimeout"] });
    const log = t.mock.method(console, "log", () => {});
    const h = loadNavigationHarness({ platform: "darwin" });
    t.after(h.cleanup);
    h.api.registerIpc();
    openPanel(h);
    const main = addMain(h);
    announceMain(h, main);
    await openFromPanel(h, "/c/abc", null, launchNote());

    t.mock.timers.tick(FLOATING_LAUNCH_NOTE_TIMEOUT_MS - 1);
    assert.equal(expiredLines(log).length, 0);
    t.mock.timers.tick(1);
    assert.equal(expiredLines(log).length, 1);
    subscribeMain(h, main);
    assert.deepEqual(notesTo(main), []);
  });

  it("forwards a withdrawal to the window holding the note", async (t) => {
    const h = loadNavigationHarness({ platform: "darwin" });
    t.after(h.cleanup);
    h.api.registerIpc();
    openPanel(h);
    const main = addMain(h);
    subscribeMain(h, main);
    await openFromPanel(h, "/c/abc", null, launchNote());

    h.ipc.get("omnigent:floating-composer:launch-note-withdraw")(fromPanel(h), {
      sessionId: "abc",
      stableId: STABLE_ID,
    });

    assert.deepEqual(notesTo(main).at(-1), {
      kind: "withdraw",
      sessionId: "abc",
      stableId: STABLE_ID,
    });
  });

  for (const goneEvent of ["destroyed", "render-process-gone"]) {
    it(`withdraws the notes a panel delivered when the panel goes away (${goneEvent})`, async (t) => {
      const h = loadNavigationHarness({ platform: "darwin" });
      t.after(h.cleanup);
      h.api.registerIpc();
      openPanel(h);
      const main = addMain(h);
      subscribeMain(h, main);
      await openFromPanel(h, "/c/abc", null, launchNote());

      // The panel's page crashed or was replaced before it could settle its note.
      h.webContents.emit(goneEvent);

      assert.deepEqual(notesTo(main).at(-1), {
        kind: "withdraw",
        sessionId: "abc",
        stableId: STABLE_ID,
      });
    });
  }

  it("drops a queued note that is withdrawn before its page subscribes", async (t) => {
    t.mock.timers.enable({ apis: ["setTimeout"] });
    const h = loadNavigationHarness({ platform: "darwin" });
    t.after(h.cleanup);
    h.api.registerIpc();
    openPanel(h);
    const main = addMain(h);
    announceMain(h, main);
    await openFromPanel(h, "/c/abc", null, launchNote());

    h.ipc.get("omnigent:floating-composer:launch-note-withdraw")(fromPanel(h), {
      sessionId: "abc",
      stableId: STABLE_ID,
    });
    subscribeMain(h, main);

    assert.deepEqual(notesTo(main), []);
  });

  it("ignores a message in the old second argument, and offers nothing", async (t) => {
    const h = loadNavigationHarness({ platform: "darwin" });
    t.after(h.cleanup);
    h.api.registerIpc();
    openPanel(h);
    const main = addMain(h);
    subscribeMain(h, main);

    const oldMessage = { text: "Fix the build", skill: null, files: [] };
    assert.deepEqual(await openFromPanel(h, "/c/abc", oldMessage), { ok: true });
    assert.deepEqual(main.sent, [["omnigent:open-path", "/c/abc"]]);
  });

  for (const [what, routePath, overrides] of [
    ["a route that isn't a session", "/settings/import", {}],
    ["a session other than the route's", "/c/abc", { sessionId: "xyz" }],
    ["a malformed stable id", "/c/abc", { stableId: "not-a-stable-id" }],
    [
      "attachment bytes that aren't a Uint8Array",
      "/c/abc",
      { files: [{ name: "a.txt", type: "text/plain", bytes: [104, 105] }] },
    ],
  ]) {
    it(`drops a note with ${what}, and opens the route alone`, async (t) => {
      const h = loadNavigationHarness({ platform: "darwin" });
      t.after(h.cleanup);
      h.api.registerIpc();
      openPanel(h);
      const main = addMain(h);
      subscribeMain(h, main);

      assert.deepEqual(await openFromPanel(h, routePath, null, launchNote(overrides)), {
        ok: true,
      });
      assert.deepEqual(main.sent, [["omnigent:open-path", routePath]]);
      assert.deepEqual(notesTo(main), []);
    });
  }

  it("settles a shown note without sending its window anything", async (t) => {
    const h = loadNavigationHarness({ platform: "darwin" });
    t.after(h.cleanup);
    h.api.registerIpc();
    openPanel(h);
    const main = addMain(h);
    subscribeMain(h, main);
    await openFromPanel(h, "/c/abc", null, launchNote());

    h.ipc.get("omnigent:floating-composer:launch-note-settle")(fromPanel(h), {
      sessionId: "abc",
      stableId: STABLE_ID,
    });
    // The settled note is gone: a later withdraw has nothing left to reach.
    h.ipc.get("omnigent:floating-composer:launch-note-withdraw")(fromPanel(h), {
      sessionId: "abc",
      stableId: STABLE_ID,
    });

    assert.deepEqual(notesTo(main), [{ kind: "show", note: launchNote() }]);
  });

  it("takes a shown note back from a document that has been replaced, so a later withdraw reaches none", async (t) => {
    const h = loadNavigationHarness({ platform: "darwin" });
    t.after(h.cleanup);
    h.api.registerIpc();
    openPanel(h);
    const main = addMain(h);
    subscribeMain(h, main);
    await openFromPanel(h, "/c/abc", null, launchNote());

    // The window navigates to a new document: the old one's shown note goes with it.
    main.webContents.emit("did-navigate");
    h.ipc.get("omnigent:floating-composer:launch-note-withdraw")(fromPanel(h), {
      sessionId: "abc",
      stableId: STABLE_ID,
    });

    assert.deepEqual(notesTo(main), [{ kind: "show", note: launchNote() }]);
  });

  it("keeps a shown note through an unsubscribe, so a later withdraw still reaches the page", async (t) => {
    const h = loadNavigationHarness({ platform: "darwin" });
    t.after(h.cleanup);
    h.api.registerIpc();
    openPanel(h);
    const main = addMain(h);
    const event = subscribeMain(h, main);
    await openFromPanel(h, "/c/abc", null, launchNote());

    // The page unsubscribes, but its document is still the one showing the note.
    h.ipc.get("omnigent:floating-composer:launch-notes")(event, false);
    h.ipc.get("omnigent:floating-composer:launch-note-withdraw")(fromPanel(h), {
      sessionId: "abc",
      stableId: STABLE_ID,
    });

    assert.deepEqual(notesTo(main), [
      { kind: "show", note: launchNote() },
      { kind: "withdraw", sessionId: "abc", stableId: STABLE_ID },
    ]);
  });

  it("sends a queued note whose message was posted once its page subscribes, then forgets it", async (t) => {
    t.mock.timers.enable({ apis: ["setTimeout"] });
    const h = loadNavigationHarness({ platform: "darwin" });
    t.after(h.cleanup);
    h.api.registerIpc();
    openPanel(h);
    const main = addMain(h);
    announceMain(h, main);
    await openFromPanel(h, "/c/abc", null, launchNote());

    // The panel's message is posted before the window's page subscribes.
    h.ipc.get("omnigent:floating-composer:launch-note-settle")(fromPanel(h), {
      sessionId: "abc",
      stableId: STABLE_ID,
    });
    subscribeMain(h, main);
    h.ipc.get("omnigent:floating-composer:launch-note-withdraw")(fromPanel(h), {
      sessionId: "abc",
      stableId: STABLE_ID,
    });

    assert.deepEqual(notesTo(main), [{ kind: "show", note: launchNote() }]);
  });

  it("expires a settled queued note at the usual time when no page takes it", async (t) => {
    t.mock.timers.enable({ apis: ["setTimeout"] });
    const log = t.mock.method(console, "log", () => {});
    const h = loadNavigationHarness({ platform: "darwin" });
    t.after(h.cleanup);
    h.api.registerIpc();
    openPanel(h);
    const main = addMain(h);
    announceMain(h, main);
    await openFromPanel(h, "/c/abc", null, launchNote());
    h.ipc.get("omnigent:floating-composer:launch-note-settle")(fromPanel(h), {
      sessionId: "abc",
      stableId: STABLE_ID,
    });

    t.mock.timers.tick(FLOATING_LAUNCH_NOTE_TIMEOUT_MS);
    assert.equal(expiredLines(log).length, 1);
    subscribeMain(h, main);
    assert.deepEqual(notesTo(main), []);
  });

  it("drops a queued note whose window has moved to another server before its page subscribes", async (t) => {
    t.mock.timers.enable({ apis: ["setTimeout"] });
    const h = loadNavigationHarness({ platform: "darwin" });
    t.after(h.cleanup);
    h.api.registerIpc();
    openPanel(h);
    const main = addMain(h);
    announceMain(h, main);
    await openFromPanel(h, "/c/abc", null, launchNote());

    const other = "https://other.example/omnigent";
    const state = h.api.windows.get(main);
    state.serverUrl = other;
    state.origin = "https://other.example";
    main.url = `${other}/`;
    subscribeMain(h, main);

    assert.deepEqual(notesTo(main), [], "the other server gets none of the note");
  });

  it("ignores a withdrawal or settlement from a main window or a foreign origin, and still sends the queued note", async (t) => {
    t.mock.timers.enable({ apis: ["setTimeout"] });
    const h = loadNavigationHarness({ platform: "darwin" });
    t.after(h.cleanup);
    h.api.registerIpc();
    openPanel(h);
    const main = addMain(h);
    announceMain(h, main);
    await openFromPanel(h, "/c/abc", null, launchNote());

    const fromMain = { sender: main.webContents, senderFrame: { url: main.url } };
    const foreign = { sender: h.webContents, senderFrame: { url: "https://evil.example/" } };
    for (const event of [fromMain, foreign]) {
      h.ipc.get("omnigent:floating-composer:launch-note-withdraw")(event, {
        sessionId: "abc",
        stableId: STABLE_ID,
      });
      h.ipc.get("omnigent:floating-composer:launch-note-settle")(event, {
        sessionId: "abc",
        stableId: STABLE_ID,
      });
    }
    assert.deepEqual(notesTo(main), [], "nothing is forwarded");

    subscribeMain(h, main);
    assert.deepEqual(notesTo(main), [{ kind: "show", note: launchNote() }]);
    // The note is still the panel's: a refused settlement would have ended it on subscribe.
    h.ipc.get("omnigent:floating-composer:launch-note-withdraw")(fromPanel(h), {
      sessionId: "abc",
      stableId: STABLE_ID,
    });
    assert.deepEqual(notesTo(main).at(-1), {
      kind: "withdraw",
      sessionId: "abc",
      stableId: STABLE_ID,
    });
  });

  it("refuses to send notes to a window that subscribes without announcing support", async (t) => {
    t.mock.timers.enable({ apis: ["setTimeout"] });
    const h = loadNavigationHarness({ platform: "darwin" });
    t.after(h.cleanup);
    h.api.registerIpc();
    openPanel(h);
    const main = addMain(h);
    const frame = { url: main.url };
    main.webContents.mainFrame = frame;
    h.ipc.get("omnigent:floating-composer:launch-notes")(
      { sender: main.webContents, senderFrame: frame },
      true,
    );

    assert.deepEqual(await openFromPanel(h, "/c/abc", null, launchNote()), { ok: true });
    assert.deepEqual(main.sent, [["omnigent:open-path", "/c/abc"]]);
  });

  it("skips a more recent window that isn't showing the app for one that is", async (t) => {
    const h = loadNavigationHarness({ platform: "darwin" });
    t.after(h.cleanup);
    h.api.registerIpc();
    openPanel(h);
    // With no focus yet, recency falls back to creation order, so the first is the most recent.
    const signingIn = addMain(h, { url: `${serverUrl}/login` });
    const showing = addMain(h);
    const built = h.calls.windowOptions.length;
    assert.deepEqual(await openFromPanel(h, "/c/abc"), { ok: true });
    assert.deepEqual(signingIn.sent, []);
    assert.deepEqual(showing.sent, [["omnigent:open-path", "/c/abc"]]);
    assert.equal(h.calls.windowOptions.length, built);
  });

  it("keeps the panel up on a main-window focus only while its page says the picker is open", (t) => {
    const h = loadNavigationHarness({ platform: "darwin" });
    t.after(h.cleanup);
    h.api.registerIpc();
    const panel = openPanel(h);
    const picker = h.ipc.get("omnigent:floating-composer:file-picker");
    picker(fromPanel(h), "open");
    h.api.floatingComposer().mainWindowFocused();
    assert.equal(panel.visible, true);
    picker(fromPanel(h), "closed");
    h.api.floatingComposer().mainWindowFocused();
    assert.equal(panel.visible, false);
  });

  for (const platform of ["darwin", "linux"]) {
    it(`on ${platform}, the close button puts away only the panel and raises nothing`, (t) => {
      t.mock.timers.enable({ apis: ["setTimeout"] });
      const h = loadNavigationHarness({ platform });
      t.after(h.cleanup);
      h.api.registerIpc();
      const main = addMain(h);
      let hides = 0;
      h.electron.app.hide = () => (hides += 1);
      const steals = [];
      h.electron.app.focus = (options) => steals.push(options);
      // Opened over another app.
      const panel = openPanel(h);
      h.ipc.get("omnigent:floating-composer:dismiss")(fromPanel(h));
      t.mock.timers.tick(0);
      assert.equal(panel.visible, false);
      assert.equal(panel.destroyed, false, "the draft stays");
      assert.equal(hides, 0, "Omnigent's other windows stay as they were");
      assert.deepEqual(steals, []);
      assert.equal(main.focused, 0);
    });
  }

  it("⇧⌘Space while the panel is open goes back to it, never to raising a window", (t) => {
    const h = loadNavigationHarness({ platform: "darwin" });
    t.after(h.cleanup);
    h.api.registerIpc();
    const panel = openPanel(h);
    // The most recent main window can't open the panel now (its page hasn't announced).
    const main = addMain(h);
    const steals = [];
    h.electron.app.focus = (options) => steals.push(options);
    h.api.openFloatingComposerFromShortcut();
    assert.equal(panel.visible, true);
    assert.equal(main.focused, 0);
    assert.deepEqual(steals, []);
  });

  it("signing in brings a main window forward, never a panel", (t) => {
    const h = loadNavigationHarness({ platform: "darwin" });
    t.after(h.cleanup);
    const steals = [];
    h.electron.app.focus = (options) => steals.push(options);
    let shown = 0;
    h.win.show = () => (shown += 1);
    h.win.focus = () => {};
    h.api.focusAfterBrowserSignIn(h.win);
    assert.equal(shown, 1);
    assert.equal(steals.length, 1);
    h.api.windows.get(h.win).role = "panel";
    h.api.focusAfterBrowserSignIn(h.win);
    assert.equal(shown, 1);
    assert.equal(steals.length, 1);
  });

  it("closes the panel when any main window of its server lands on its sign-in page", (t) => {
    const h = loadNavigationHarness({ platform: "darwin" });
    t.after(h.cleanup);
    const panel = openPanel(h);
    // Never announced support: the watch lasts as long as the window, whatever its page did.
    const main = addMain(h);
    h.api.closePanelsOnSignIn(main);
    main.webContents.emit("did-navigate");
    assert.equal(panel.destroyed, false);
    main.url = `${serverUrl}/login`;
    main.webContents.emit("did-navigate");
    assert.equal(panel.destroyed, true);
  });

  it("counts a panel as current only while it shows its page with a live renderer", (t) => {
    const h = loadNavigationHarness({ platform: "darwin" });
    t.after(h.cleanup);
    openPanel(h);
    const current = (server = serverUrl) => h.api.floatingComposerPanelIsCurrent(h.win, server);
    h.setUrl(`${serverUrl}/compose/floating?draft=1`);
    assert.equal(current(), true);
    assert.equal(current("https://other.example"), false);
    for (const elsewhere of [
      `${serverUrl}/c/abc`,
      // The same page under another server's mount, or on another origin, isn't this panel's.
      "https://host.example/other/compose/floating",
      "https://evil.example/ml/omnigents/compose/floating",
    ]) {
      h.setUrl(elsewhere);
      assert.equal(current(), false, elsewhere);
    }
    h.setUrl(`${serverUrl}/compose/floating`);
    h.webContents.isCrashed = () => true;
    assert.equal(current(), false);
  });

  for (const [event, args, what] of [
    ["did-navigate", [], "a full navigation"],
    ["did-navigate-in-page", [`${serverUrl}/c/abc`, true], "its own router"],
  ]) {
    it(`closes a panel that leaves its page by ${what}, and keeps one that stays`, async (t) => {
      const h = loadNavigationHarness({ platform: "darwin" });
      t.after(h.cleanup);
      const panel = openPanel(h);
      h.setUrl(`${serverUrl}/compose/floating`);
      h.webContents.emitWith(event, {}, ...args);
      await new Promise((resolve) => {
        setTimeout(resolve, 5);
      });
      assert.equal(panel.destroyed, false);
      h.setUrl(`${serverUrl}/c/abc`);
      h.webContents.emitWith(event, {}, ...args);
      await new Promise((resolve) => {
        setTimeout(resolve, 5);
      });
      assert.equal(panel.destroyed, true);
    });
  }

  it("closes a panel whose renderer crashed, and builds a fresh one on the next open", async (t) => {
    const h = loadNavigationHarness({ platform: "darwin" });
    t.after(h.cleanup);
    const panel = openPanel(h);
    const built = h.calls.windowOptions.length;
    h.webContents.isCrashed = () => true;
    h.webContents.emitWith("render-process-gone", {}, { reason: "crashed" });
    await new Promise((resolve) => {
      setTimeout(resolve, 5);
    });
    assert.equal(panel.destroyed, true);
    h.webContents.isCrashed = () => false;
    h.api.floatingComposer().show(serverUrl);
    assert.equal(h.calls.windowOptions.length, built + 1);
  });

  it("closes a panel instead of showing it the setup page", async (t) => {
    const h = loadNavigationHarness({ platform: "darwin" });
    t.after(h.cleanup);
    const panel = openPanel(h);
    const loads = h.calls.loadFile.length;
    await h.api.loadSetupPage(h.win);
    assert.equal(panel.destroyed, true);
    assert.equal(h.calls.loadFile.length, loads);
  });
});

describe("deep links with a panel open", () => {
  it("open in the server's main window, not a focused panel of that server", async (t) => {
    const h = loadNavigationHarness({
      serverUrl: "http://localhost:6767/",
      deepLinks: { ...require("../src/deepLink"), acceptCliDeepLink: async () => true },
    });
    t.after(h.cleanup);
    const panelSends = [];
    const panel = {
      isDestroyed: () => false,
      webContents: {
        getURL: () => "http://localhost:6767/compose/floating",
        send: (channel) => panelSends.push(channel),
      },
    };
    // The panel comes first in the window map and has focus.
    const mainState = h.api.windows.get(h.win);
    h.api.windows.delete(h.win);
    h.api.windows.set(panel, { ...mainState, role: "panel" });
    h.api.windows.set(h.win, mainState);
    h.electron.BrowserWindow.getFocusedWindow = () => panel;
    await h.api.handleDeepLink("omnigent://localhost:6767/");
    assert.deepEqual(
      h.calls.progress.filter(({ channel }) => channel === "omnigent:open-path"),
      [{ channel: "omnigent:open-path", data: "/" }],
    );
    assert.deepEqual(panelSends, []);
  });

  for (const [mainOpen, opensDefault] of [
    [false, true],
    [true, false],
  ]) {
    const when = mainOpen ? "a main window is still open" : "only a panel and a utility window are";
    it(`${opensDefault ? "open" : "don't open"} the default window after a cancelled link when ${when}`, async (t) => {
      const h = loadNavigationHarness({
        deepLinks: { ...require("../src/deepLink"), acceptCliDeepLink: async () => false },
      });
      t.after(h.cleanup);
      if (!mainOpen) h.api.windows.delete(h.win);
      const panel = { isDestroyed: () => false };
      h.api.windows.set(panel, { origin: "https://host.example", role: "panel" });
      // The utility window (a find bar, About) isn't in the window map.
      h.electron.BrowserWindow.getAllWindows = () => [panel, { isDestroyed: () => false }];
      h.electron.app.isReady = () => true;
      const built = h.calls.windowOptions?.length ?? 0;
      h.api.enqueueDeepLink("omnigent://localhost:6767/");
      await new Promise(setImmediate);
      assert.equal((h.calls.windowOptions?.length ?? 0) - built, opensDefault ? 1 : 0);
    });
  }
});

describe("deep-link ingestion wiring (src/main.js)", () => {
  it("registers open-url with preventDefault + enqueueDeepLink as live code", () => {
    assert.match(
      liveCode,
      /app\.on\("open-url"[\s\S]{0,120}event\.preventDefault\(\)[\s\S]{0,80}enqueueDeepLink\(/,
      [
        "main.js no longer handles the macOS `open-url` event. Without preventDefault",
        "the OS also hands the URL to the default browser, and without enqueueDeepLink",
        "the pre-ready race (open-url can fire before whenReady) touches windows that",
        "don't exist yet. Restore app.on('open-url') → preventDefault + enqueueDeepLink.",
      ].join(" "),
    );
  });

  it("scans second-instance argv for omnigent:// and enqueues as live code", () => {
    assert.match(
      liveCode,
      /app\.on\("second-instance"[\s\S]{0,220}startsWith\("omnigent:\/\/"\)[\s\S]{0,60}enqueueDeepLink\(/,
      [
        "main.js no longer scans second-instance argv for omnigent://. Windows/Linux",
        "warm-start deep links (a second launch funneled by the single-instance lock)",
        "would be ignored. Restore the argv scan → enqueueDeepLink inside second-instance.",
      ].join(" "),
    );
  });

  it("registers the omnigent:// scheme as live code", () => {
    assert.match(
      liveCode,
      /setAsDefaultProtocolClient\("omnigent"\)/,
      [
        "main.js no longer calls app.setAsDefaultProtocolClient('omnigent'), so dev",
        "(`electron .`) clicks on an omnigent:// link won't route to the running dev",
        "instance. The packaged build's manifest registration is separate (package.json",
        "build.protocols). Restore the runtime call.",
      ].join(" "),
    );
  });

  it("gates the launch window on pending deep links as live code", () => {
    assert.match(
      liveCode,
      /pendingDeepLinks\.length > 0[\s\S]{0,80}drainPendingDeepLinks\(\)/,
      [
        "main.js no longer drains pending deep links instead of opening the default",
        "launch window, so a startup deep link would open a redundant default window",
        "next to the deep-link window. Restore the pendingDeepLinks gate in whenReady.",
      ].join(" "),
    );
  });

  it("drains the queue serialized via handleDeepLink as live code", () => {
    assert.match(
      liveCode,
      /void handleDeepLink\(/,
      [
        "main.js no longer calls handleDeepLink from the drain, so queued deep links",
        "would never be opened. Restore `void handleDeepLink(next)` in drainPendingDeepLinks.",
      ].join(" "),
    );
  });

  it("routes in-place navigation through the omnigent:open-path channel", () => {
    assert.match(
      liveCode,
      /send\("omnigent:open-path"/,
      [
        "main.js no longer sends omnigent:open-path to the SPA, so reuse-inplace deep",
        "links would focus a window without navigating it. Restore sendOpenPath's",
        "webContents.send('omnigent:open-path', path).",
      ].join(" "),
    );
  });

  it("decides via chooseDeepLinkStrategy as live code", () => {
    assert.match(
      liveCode,
      /chooseDeepLinkStrategy\(\{[\s\S]{0,80}targetOrigin[\s\S]{0,260}knownOrigins:/,
      [
        "main.js no longer drives deep-link window selection through the PURE",
        "chooseDeepLinkStrategy (unit-tested in deepLink.test.js). Inlining the",
        "decision would lose the reuse/reload/consent table. Restore the call.",
      ].join(" "),
    );
  });

  it("reloads/repoints via loadServerUrl(..., parsed.path) as live code", () => {
    assert.match(
      liveCode,
      /loadServerUrl\(\w+, \w+, parsed\.path\)/,
      [
        "main.js no longer reloads/repoints through loadServerUrl, so the mount-aware",
        "join and the clean-serverUrl identity (no /c/<id>) could be bypassed by a",
        "raw win.loadURL. Restore a loadServerUrl(<win>, <serverUrl>, parsed.path) call.",
      ].join(" "),
    );
  });

  it("runs the workspace mount probe only AFTER consent (no pre-consent SSRF)", () => {
    // The probe (expandDatabricksWorkspaceUrl) makes an HTTP request to the
    // link's host. For an UNKNOWN server that host is attacker-chosen, so the
    // probe must not run until the user has consented — otherwise clicking a
    // link probes an arbitrary host (SSRF / info disclosure) with no approval.
    // Guard that the probe call follows confirmOpenDeepLink inside the
    // consent-unknown branch, and does NOT appear before chooseDeepLinkStrategy.
    assert.match(
      liveCode,
      /confirmOpenDeepLink\(parent, targetOrigin\)[\s\S]{0,300}expandDatabricksWorkspaceUrl\(targetOrigin\)/,
      [
        "handleDeepLink no longer defers expandDatabricksWorkspaceUrl until AFTER",
        "confirmOpenDeepLink. A deep link to an unknown (attacker-chosen) server would",
        "make a pre-consent HTTP request to that host (SSRF / info disclosure). Move the",
        "probe into the consent-unknown branch, after confirmOpenDeepLink — the consent",
        "decision can run on parsed.origin (no fetch) since the probe only appends a path",
        "under the same origin.",
      ].join(" "),
    );
    assert.doesNotMatch(
      liveCode,
      /function handleDeepLink\(raw\)\s*\{[\s\S]{0,500}expandDatabricksWorkspaceUrl\(/,
      [
        "expandDatabricksWorkspaceUrl reappeared in the pre-decision section of",
        "handleDeepLink, reopening the pre-consent SSRF. The probe must run only after",
        "confirmOpenDeepLink (in the consent-unknown branch), not before chooseDeepLinkStrategy.",
      ].join(" "),
    );
  });
});

// HTTP 4xx/5xx commits as a successful Chromium navigation (empty body → black
// window against backgroundColor), so did-fail-load never fires. did-navigate
// carries httpResponseCode for main-frame navigations — fall back to setup
// with ?error=&url= the same way the net-error path does.
describe("HTTP error status fallback (src/main.js)", () => {
  // loadSetupPage defers its navigation to the next tick (see main.js), so the
  // fallback's loadFile lands a macrotask after the event is emitted.
  const flush = () =>
    new Promise((resolve) => {
      setTimeout(resolve, 0);
    });

  it("routes a 404 to the setup error surface with the mounted server URL", async (t) => {
    const harness = loadNavigationHarness();
    t.after(harness.cleanup);

    harness.emit("did-navigate", "https://host.example/ml/omnigents/health", 404, "Not Found");
    await flush();

    assert.equal(harness.calls.loadFile.length, 1);
    assert.equal(harness.calls.loadFile[0][0], harness.api.SETUP_PAGE);
    const params = new URLSearchParams(harness.calls.loadFile[0][1].search);
    assert.equal(params.get("error"), "404 Not Found");
    assert.equal(params.get("url"), "https://host.example/ml/omnigents");
  });

  it("routes a 503 to the same setup error surface", async (t) => {
    const harness = loadNavigationHarness();
    t.after(harness.cleanup);

    harness.emit("did-navigate", "https://host.example/ml/omnigents/", 503, "Service Unavailable");
    await flush();

    assert.equal(harness.calls.loadFile.length, 1);
    const params = new URLSearchParams(harness.calls.loadFile[0][1].search);
    assert.equal(params.get("error"), "503 Service Unavailable");
    assert.equal(params.get("url"), "https://host.example/ml/omnigents");
  });

  it("does not fall back for successful or redirect navigations", async (t) => {
    const harness = loadNavigationHarness();
    t.after(harness.cleanup);

    harness.emit("did-navigate", "https://host.example/ml/omnigents/", 200, "OK");
    harness.emit("did-navigate", "https://host.example/ml/omnigents/login", 302, "Found");
    await flush();

    assert.deepEqual(harness.calls.loadFile, []);
  });

  it("ignores a duplicate failure after the first fallback unpins the window", async (t) => {
    const harness = loadNavigationHarness();
    t.after(harness.cleanup);

    const failedUrl = "https://host.example/ml/omnigents/health";
    harness.emit("did-navigate", failedUrl, 503, "Service Unavailable");

    assert.equal(harness.api.windows.get(harness.win).origin, null);
    // Unpinning makes the origin guard reject re-entry.
    harness.emit("did-navigate", failedUrl, 503, "Service Unavailable");
    await flush();

    assert.equal(harness.calls.loadFile.length, 1);
  });

  const workspace = "https://workspace.cloud.databricks.com/omnigent";
  const page = `${workspace}/c/conv_1`;
  function workspaceHarness(t, delays, options = {}) {
    const h = loadNavigationHarness({
      serverUrl: workspace,
      databricksMode: "browser",
      ...options,
    });
    t.after(h.cleanup);
    h.api.setReconnectDelaysMs(delays);
    return h;
  }

  for (const [code, text] of [
    [429, "Too Many Requests"],
    [503, "Service Unavailable"],
  ]) {
    it(`retries a Databricks workspace's ${code} behind the overlay, until retries run out`, async (t) => {
      const retrying = workspaceHarness(t, [40]);
      retrying.emit("did-navigate", page, code, text);
      await flush();
      assert.equal(retrying.overlay.hint, "Databricks isn't responding.");
      assert.deepEqual(retrying.calls.loadFile, []);
      assert.equal(retrying.api.windows.get(retrying.win).origin, null);
      retrying.overlay.cancel();

      const exhausted = workspaceHarness(t, []);
      exhausted.emit("did-navigate", page, code, text);
      await flush();
      for (const h of [retrying, exhausted]) {
        const params = new URLSearchParams(h.calls.loadFile[0][1].search);
        assert.deepEqual([params.get("error"), params.get("url")], [`${code} ${text}`, workspace]);
        assert.equal(h.overlay.hint, null);
      }
    });
  }

  it("reopens the page after a 503 during a reconnect", async (t) => {
    let loads = 0;
    const h = workspaceHarness(t, [20, 20], {
      loadURL: async (url) => {
        if (loads++ === 0) h.emit("did-navigate", url, 503, "Service Unavailable");
      },
    });
    h.emit("did-navigate", page, 503, "Service Unavailable");
    await until(
      () => h.api.windows.get(h.win).origin && h.calls.loadURL.length === 2,
      "the reconnect",
    );
    assert.deepEqual(h.calls.loadURL, [[page], [page]]);
    // Both 503s stayed behind the overlay; success hides it.
    assert.deepEqual(h.calls.loadFile, []);
    assert.equal(h.overlay.shows.length, 2);
    assert.equal(h.overlay.hint, null);
    assert.equal(h.api.windows.get(h.win).origin, new URL(workspace).origin);
    assert.ok(h.calls.auth.every((call) => call[2].interactive === false));
  });

  it("keeps the plain fallback for a Databricks 404, a 403 without a session, and other servers' 503", async (t) => {
    const notFound = workspaceHarness(t, [20]);
    notFound.emit("did-navigate", page, 404, "Not Found");
    // No renewable session is attached to this window, so there is nothing to check.
    const forbidden = workspaceHarness(t, [20]);
    forbidden.emit("did-navigate", page, 403, "Forbidden");
    const other = loadNavigationHarness();
    t.after(other.cleanup);
    other.api.setReconnectDelaysMs([20]);
    other.emit("did-navigate", "https://host.example/ml/omnigents/", 503, "Service Unavailable");
    await wait(60);
    for (const [h, error] of [
      [notFound, "404 Not Found"],
      [forbidden, "403 Forbidden"],
      [other, "503 Service Unavailable"],
    ]) {
      assert.equal(h.calls.loadFile.length, 1);
      const params = new URLSearchParams(h.calls.loadFile[0][1].search);
      assert.equal(params.get("error"), error);
      assert.deepEqual(h.overlay.shows, []);
      assert.deepEqual(h.calls.loadURL, []);
    }
  });

  it("keeps the network-error fallback and ignores ERR_ABORTED", async (t) => {
    const harness = loadNavigationHarness();
    t.after(harness.cleanup);

    harness.emit(
      "did-fail-load",
      -105,
      "NAME_NOT_RESOLVED",
      "https://host.example/ml/omnigents/",
      true,
    );
    await flush();
    assert.equal(harness.calls.loadFile.length, 1);

    const aborted = loadNavigationHarness();
    t.after(aborted.cleanup);
    aborted.emit("did-fail-load", -3, "ABORTED", "https://host.example/ml/omnigents/", true);
    await flush();
    assert.deepEqual(aborted.calls.loadFile, []);
  });
});

// While a Databricks workspace is unreachable (e.g. VPN reconnecting after wake),
// browser-auth windows keep their page under an overlay and reconnect silently.
describe("Databricks reconnect overlay (src/main.js)", () => {
  const workspace = "https://workspace.cloud.databricks.com/omnigent";
  const origin = new URL(workspace).origin;
  const page = `${workspace}/c/conv_1?tab=chat`;
  const failLoad = (h, url = page, code = -105, desc = "ERR_NAME_NOT_RESOLVED") =>
    h.emit("did-fail-load", code, desc, url, true);
  const setupParams = (h, index = -1) =>
    Object.fromEntries(new URLSearchParams(h.calls.loadFile.at(index)[1].search));

  function browserHarness(t, delays, options = {}) {
    const h = loadNavigationHarness({
      serverUrl: workspace,
      databricksMode: "browser",
      ...options,
    });
    t.after(h.cleanup);
    h.api.setReconnectDelaysMs(delays);
    return h;
  }

  it("retries every 5s for a minute, every 10s for another, then every minute", (t) => {
    const h = loadNavigationHarness();
    t.after(h.cleanup);
    // Attempts, not elapsed time: timers keep running through sleep.
    assert.deepEqual(
      [...h.api.reconnectDelaysMs()],
      [...Array(12).fill(5_000), ...Array(6).fill(10_000)],
    );
    // Only network failures use the minute-long retries.
    assert.equal(h.api.reconnectSlowDelayMs(), 60_000);
    assert.equal(h.api.blockedHintDelayMs(), 30_000);
  });

  const setupEvent = (h) => ({
    sender: h.webContents,
    senderFrame: { url: `file://${h.api.SETUP_PAGE}` },
  });

  it("retries an unreachable page load behind the overlay until the page reopens", async (t) => {
    let loads = 0;
    const h = browserHarness(t, [25, 25], {
      loadURL: async (url) => {
        if (loads++ > 0) return;
        failLoad(h, url);
        throw new Error("ERR_NAME_NOT_RESOLVED (-105) loading url");
      },
    });
    failLoad(h);
    await wait(10);
    assert.equal(h.overlay.hint, "Check your network connection.");
    assert.equal(h.api.windows.get(h.win).origin, null);
    await until(
      () => h.calls.loadURL.length === 2 && h.api.windows.get(h.win).origin === origin,
      "the reopened page",
    );
    // The first silent retry failed to load as well; the second reopened the page.
    assert.deepEqual(h.calls.loadURL, [[page], [page]]);
    assert.deepEqual(h.calls.loadFile, [], "the page stays underneath; setup never loads");
    assert.equal(h.overlay.hint, null);
    assert.ok(h.calls.auth.every((call) => call[2].interactive === false));
  });

  it("reconnects behind the overlay when the workspace never responds", async (t) => {
    let loads = 0;
    const h = browserHarness(t, [25], {
      loadURL: () => (loads++ === 0 ? new Promise(() => {}) : Promise.resolve()),
    });
    h.api.setServerResponseTimeoutMs(20);
    await assert.rejects(h.api.loadServerUrl(h.win, workspace, undefined, { loadUrl: page }), {
      code: "ERR_TIMED_OUT",
    });
    assert.equal(h.overlay.hint, "Check your network connection.");
    assert.equal(h.calls.loading.at(-1).action, "hide");
    await until(
      () => h.calls.loadURL.length === 2 && h.api.windows.get(h.win).origin === origin,
      "the reopened page",
    );
    assert.deepEqual(h.calls.loadURL, [[page], [page]]);
    assert.deepEqual(h.calls.loadFile, []);
    assert.equal(h.overlay.hint, null);
  });

  it("keeps the overlay up when a background session retry fails", async (t) => {
    const h = browserHarness(t, [20, 20], {
      ensureSession: async () => {
        throw new TypeError("fetch failed");
      },
    });
    failLoad(h);
    await until(() => h.calls.auth.length === 1, "the background retry");
    await wait(10);
    assert.deepEqual(h.calls.loadFile, []);
    assert.equal(h.overlay.hint, "Check your network connection.");
    // The overlay explains the retry; no loading indicator stacks on top of it.
    assert.deepEqual(
      h.calls.loading.filter((call) => call.action === "show"),
      [],
    );
  });

  it("covers the setup page when a Connect's page load fails", async (t) => {
    let loads = 0;
    const h = browserHarness(t, [25], {
      loadURL: async (url) => {
        if (loads++ > 0) return;
        failLoad(h, url);
        throw new Error("ERR_NAME_NOT_RESOLVED (-105) loading url");
      },
    });
    h.api.registerIpc();
    h.setUrl(`file://${h.api.SETUP_PAGE}?url=${encodeURIComponent(workspace)}`);
    const result = await h.ipc.get("omnigent:set-server-url")(setupEvent(h), workspace, {
      requestId: "connect",
    });
    // No raw error for the setup page to show: the overlay explains and retries.
    assert.equal(result.error, undefined);
    assert.equal(h.overlay.hint, "Check your network connection.");
    await until(() => h.calls.loadURL.length === 2, "the reconnect");
    assert.equal(h.overlay.hint, null);
    assert.deepEqual(h.calls.loadFile, []);
  });

  it("reopens the mounted page after a Cancel, then Connect while offline", async (t) => {
    let online = false;
    const originalFetch = globalThis.fetch;
    globalThis.fetch = async () => {
      if (!online) throw new TypeError("fetch failed");
      return { headers: new Headers({ server: "databricks" }) };
    };
    t.after(() => {
      globalThis.fetch = originalFetch;
    });
    const h = browserHarness(t, [], {
      normalizeServer: urlHelpers.normalizeUrl,
      expandWorkspace: urlHelpers.expandDatabricksWorkspaceUrl,
      ensureSession: async (_ses, sessionOrigin) => {
        if (!online) throw new TypeError("fetch failed");
        return sessionOrigin;
      },
    });
    h.api.registerIpc();
    failLoad(h);
    await wait(1);
    h.overlay.cancel();
    await until(() => h.calls.loadFile.length === 1, "the setup page");
    // The setup form keeps the mounted URL for the next Connect.
    assert.equal(h.overlay.hint, null);
    assert.equal(setupParams(h).url, workspace);
    h.api.setReconnectDelaysMs([20]);
    const result = await h.ipc.get("omnigent:set-server-url")(setupEvent(h), setupParams(h).url, {
      requestId: "connect",
    });
    assert.equal(result.reconnecting, true);
    assert.equal(h.overlay.hint, "Check your network connection.");
    online = true;
    await until(() => h.calls.loadURL.length === 1, "the reconnect");
    assert.deepEqual(h.calls.loadURL, [[workspace]]);
    assert.equal(h.overlay.hint, null);
  });

  it("waits while offline without using up retries", async (t) => {
    const h = browserHarness(t, [20], {
      ensureSession: async () => {
        throw Object.assign(new Error("HTTP 503"), { status: 503 });
      },
    });
    h.connectivity.online = false;
    await assert.rejects(h.api.loadServerUrl(h.win, workspace));
    await wait(100);
    // Several checks passed while offline; none spent the one retry.
    assert.equal(h.calls.auth.length, 1);
    assert.equal(h.overlay.hint, "Databricks isn't responding.");
    h.connectivity.online = true;
    await until(() => h.calls.auth.length === 2, "the retry once online");
    // That was the one retry, so the server error now shows the setup page.
    await until(() => h.calls.loadFile.length === 1, "the setup page");
    assert.equal(h.overlay.hint, null);
  });

  const unreachable = "Check your network connection.";
  const blocked = "Databricks blocked this network. Connect from a network the workspace allows.";
  for (const event of ["resume", "unlock-screen"]) {
    // [renewal failure, overlay hint before the wake, overlay hints shown from the wake on]
    for (const [failure, hint, sinceWake] of [
      [() => new TypeError("fetch failed"), unreachable, [unreachable, unreachable]],
      // Refusals after wake wait again before saying the network is blocked.
      [
        () => Object.assign(new Error("HTTP 403"), { errorCode: "IP_ACL_BLOCKED" }),
        blocked,
        ["", "", blocked],
      ],
    ]) {
      it(`starts the fast retries over on ${event} after "${failure().message}"`, async (t) => {
        const h = browserHarness(t, [20], {
          ensureSession: async () => {
            throw failure();
          },
        });
        h.api.setReconnectSlowDelayMs(60_000);
        h.api.setBlockedHintDelayMs(300);
        await assert.rejects(h.api.loadServerUrl(h.win, workspace));
        await until(() => h.calls.auth.length === 2, "the fast retry");
        await until(() => h.overlay.hint === hint, "the hint before the wake");
        // The next retry is a minute away.
        assert.equal(h.calls.auth.length, 2);
        const wakeShows = h.overlay.shows.length;
        h.powerMonitor.emit(event);
        assert.equal(h.overlay.hint, sinceWake[0]);
        await until(() => h.calls.auth.length === 3, `a fast retry after ${event}`);
        // The fast retry falls within any restarted wait; the hint returns once it ends.
        await until(
          () => h.overlay.shows.length >= wakeShows + sinceWake.length,
          "the overlay after the retry",
        );
        assert.deepEqual(h.overlay.shows.slice(wakeShows), sinceWake);
        assert.deepEqual(h.calls.loadFile, []);
      });
    }

    it(`restarts a blocked-network wait still running on ${event}`, async (t) => {
      const h = browserHarness(t, [20], {
        ensureSession: async () => {
          throw Object.assign(new Error("HTTP 403"), { errorCode: "IP_ACL_BLOCKED" });
        },
      });
      h.api.setReconnectSlowDelayMs(60_000);
      h.api.setBlockedHintDelayMs(600);
      await assert.rejects(h.api.loadServerUrl(h.win, workspace));
      await until(() => h.calls.auth.length === 2, "the fast retry");
      await wait(300);
      assert.equal(h.overlay.hint, "");
      const wokeAt = Date.now();
      h.powerMonitor.emit(event);
      await until(() => h.overlay.hint === blocked, "the hint after the restarted wait");
      // Not at the first refusal's deadline, about 300 ms after the wake.
      assert.ok(Date.now() - wokeAt >= 590, `hint ${Date.now() - wokeAt} ms after ${event}`);
    });
  }

  it("waits again for the blocked-network hint after an unreachable retry", async (t) => {
    const failures = [
      Object.assign(new Error("HTTP 403"), { errorCode: "IP_ACL_BLOCKED" }),
      new TypeError("fetch failed"),
      Object.assign(new Error("HTTP 403"), { errorCode: "IP_ACL_BLOCKED" }),
    ];
    // The unreachable stretch outlasts the first blocked wait.
    const h = browserHarness(t, [10, 200, 60_000], {
      ensureSession: async () => {
        throw failures.shift();
      },
    });
    h.api.setBlockedHintDelayMs(100);
    await assert.rejects(h.api.loadServerUrl(h.win, workspace));
    await until(() => h.calls.auth.length === 3, "the second blocked retry");
    await until(() => h.overlay.hint === blocked, "the blocked-network hint");
    assert.deepEqual(h.overlay.shows, ["", unreachable, "", blocked]);
    h.api.cancelReconnect(h.win);
  });

  it("returns a failed deep link to its conversation", async (t) => {
    let first = true;
    const h = browserHarness(t, [25], {
      ensureSession: async (_ses, sessionOrigin) => {
        if (!first) return sessionOrigin;
        first = false;
        throw new TypeError("fetch failed");
      },
    });
    await assert.rejects(h.api.loadServerUrl(h.win, workspace, "/c/conv_1"));
    await until(() => h.calls.loadURL.length === 1, "the reconnect");
    assert.deepEqual(h.calls.loadURL, [[`${workspace}/c/conv_1`]]);
    assert.equal(h.overlay.hint, null);
  });

  // [failure, session renewal, start the reconnect, hint when stopped, Cancel's final message]
  for (const [failure, ensureSession, start, hint, finalMessage] of [
    [
      "an unreachable page",
      undefined,
      (h, url) => failLoad(h, url),
      unreachable,
      "Couldn't reach Databricks. Check your network connection, then click Connect.",
    ],
    // Stopping during the blocked-network wait keeps its hint from showing later.
    [
      "an IP access list refusal",
      async () => {
        throw Object.assign(new Error("HTTP 403"), { errorCode: "IP_ACL_BLOCKED" });
      },
      (h) => h.api.loadServerUrl(h.win, workspace).catch(() => {}),
      "",
      "Databricks blocked this network. Connect from a network the workspace allows, then click Connect.",
    ],
  ]) {
    it(`stops on Cancel, Change Server, a new connection, or closing the window after ${failure}`, async (t) => {
      const cancelled = browserHarness(t, [40], { ensureSession });
      const changed = browserHarness(t, [40], { ensureSession });
      const connected = browserHarness(t, [40], {
        expandWorkspace: async () => "http://127.0.0.1:1/",
        ensureSession,
      });
      const closed = browserHarness(t, [40], { ensureSession });
      const all = [cancelled, changed, connected, closed];
      for (const h of all) h.api.setBlockedHintDelayMs(300);
      closed.api.createWindow(workspace);
      connected.api.registerIpc();
      await wait(10);
      const closedLoads = [...closed.calls.loadURL];
      for (const h of [cancelled, changed, connected]) start(h, page);
      start(closed, workspace);
      await wait(10);
      for (const h of all) assert.equal(h.overlay.hint, hint);
      cancelled.overlay.cancel();
      changed.api.loadSetupPage(changed.win);
      void connected.ipc.get("omnigent:set-server-url")(
        setupEvent(connected),
        "http://127.0.0.1:1/",
      );
      closed.emitWindow("closed");
      // Past both the next retry and the blocked-network wait.
      await wait(350);
      for (const h of all) assert.equal(h.overlay.hint, null);
      for (const h of [cancelled, changed]) assert.deepEqual(h.calls.loadURL, []);
      assert.deepEqual(connected.calls.loadURL, [["http://127.0.0.1:1/"]]);
      // Only the window's own initial load ran, if its session allowed it.
      assert.deepEqual(closed.calls.loadURL, closedLoads);
      // Cancel shows the final message.
      assert.deepEqual(setupParams(cancelled), { error: finalMessage, url: workspace });
    });
  }

  it("does not retry credential failures", async (t) => {
    const h = browserHarness(t, [25], {
      ensureSession: async () => {
        throw Object.assign(new Error("expired with no refresh token"), {
          errorCode: "NO_REFRESH_TOKEN",
        });
      },
    });
    await assert.rejects(h.api.loadServerUrl(h.win, workspace));
    await wait(50);
    assert.equal(h.calls.auth.length, 1);
    assert.deepEqual(setupParams(h), {
      error: "Session expired. Connect to sign in again.",
      url: workspace,
    });
  });

  it("goes straight to setup for other windows and non-network errors", async (t) => {
    const embedded = loadNavigationHarness({
      isPackaged: true,
      serverUrl: workspace,
      databricksMode: "embedded",
      internalFeatures: true,
    });
    t.after(embedded.cleanup);
    embedded.api.setReconnectDelaysMs([1]);
    failLoad(embedded);

    const local = loadNavigationHarness({ serverUrl: "http://127.0.0.1:8000/" });
    t.after(local.cleanup);
    local.api.setReconnectDelaysMs([1]);
    failLoad(local, "http://127.0.0.1:8000/");

    const redirects = browserHarness(t, [1]);
    failLoad(redirects, page, -310, "ERR_TOO_MANY_REDIRECTS");
    await wait(20);

    for (const h of [embedded, local, redirects]) {
      assert.deepEqual(h.calls.loadURL, []);
      assert.deepEqual(h.calls.auth, []);
      assert.equal(h.calls.loadFile.length, 1);
      assert.deepEqual(h.overlay.shows, []);
    }
    assert.equal(setupParams(embedded).error, "ERR_NAME_NOT_RESOLVED (-105)");
    assert.equal(setupParams(redirects).error, "ERR_TOO_MANY_REDIRECTS (-310)");
  });
});

// The real session bridge and renewal lifecycle against a faked workspace: off the
// VPN, the workspace IP access list refuses session-create.
describe("VPN drop and reconnect against faked workspace responses (src/main.js)", () => {
  const workspace = "https://workspace.cloud.databricks.com/omnigent";
  const origin = new URL(workspace).origin;
  const blocked = "Databricks blocked this network. Check that you're connected to the VPN";
  const shown = (h) => Object.fromEntries(new URL(h.webContents.getURL()).searchParams);

  async function connected(t, delays) {
    const network = createWorkspaceNetwork(origin);
    const h = loadNavigationHarness({
      isPackaged: true,
      serverUrl: workspace,
      databricksMode: "browser",
      internalFeatures: true,
      network,
    });
    t.after(h.cleanup);
    h.api.setReconnectDelaysMs(delays);
    await h.api.loadServerUrl(h.win, workspace, "/c/123");
    assert.deepEqual(h.calls.loadURL, [[`${workspace}/c/123`]]);
    return { h, network };
  }

  const loginRedirect = (h) =>
    h.webRequest.beforeRequest(
      {
        webContentsId: h.webContents.id,
        url: `${origin}/login?next_url=%2Fomnigent`,
        resourceType: "mainFrame",
      },
      () => {},
    );
  for (const [trigger, drop] of [
    ["the session cookie is removed", (_h, network) => network.removeCookie()],
    ["the workspace redirects to login", loginRedirect],
    ["a reload is refused", (h) => h.emit("did-navigate", `${workspace}/c/456`, 403, "Forbidden")],
  ]) {
    it(`reconnects by itself when the VPN returns after ${trigger} off the VPN`, async (t) => {
      const { h, network } = await connected(t, Array(6).fill(40));
      h.api.setBlockedHintDelayMs(100);
      h.emit("did-navigate", `${workspace}/c/456`, 200, "OK");
      network.verdict = "blocked";
      drop(h, network);
      await until(() => h.overlay.hint !== null, "the reconnecting overlay");
      // The conversation stays underneath, no longer trusted, behind a hint-less overlay.
      assert.equal(h.overlay.shows[0], "");
      assert.equal(h.api.windows.get(h.win).origin, null);
      assert.deepEqual(h.calls.loadFile, []);
      // Connect, the blocked renewal, then blocked background retries outlasting the wait.
      // The first refusal's wait holds across them, so the hint comes during the fast retries.
      await until(() => h.overlay.hint === `${blocked}.`, "the blocked-network hint");
      assert.ok(
        network.sessionCreates >= 3 && network.sessionCreates < 8,
        `${network.sessionCreates} session-creates before the hint`,
      );
      network.verdict = "allow";
      await until(() => h.calls.loadURL.length === 2, "the reconnect");
      // Back on the page the user was on; setup never showed.
      assert.deepEqual(h.calls.loadURL.at(-1), [`${workspace}/c/456`]);
      assert.equal(h.api.windows.get(h.win).origin, origin);
      assert.equal(h.overlay.hint, null);
      assert.deepEqual(h.calls.loadFile, []);
      const settled = network.sessionCreates;
      await wait(100);
      assert.equal(network.sessionCreates, settled);
      assert.equal(h.calls.loadURL.length, 2);
      assert.ok(h.calls.auth.every((call) => call[2].interactive === false));
      assert.equal(network.browserSignIns, 0);
    });
  }

  it("shows a reload's 403 on the setup page when the session still renews", async (t) => {
    const { h, network } = await connected(t, [20]);
    const sessionCreates = network.sessionCreates;
    h.emit("did-navigate", `${workspace}/c/456`, 403, "Forbidden");
    await until(() => h.calls.loadFile.length === 1, "the setup page");
    assert.deepEqual(shown(h), { error: "403 Forbidden", url: workspace });
    assert.equal(network.sessionCreates, sessionCreates + 1);
    assert.deepEqual(h.overlay.shows, []);
    await wait(60);
    assert.equal(network.sessionCreates, sessionCreates + 1);
    assert.equal(h.calls.loadURL.length, 1);
    assert.equal(network.browserSignIns, 0);
  });

  for (const verdict of ["allow", "blocked", "forbidden"]) {
    it(`leaves a newer page load alone when a reload's session check ends in ${verdict}`, async (t) => {
      const { h, network } = await connected(t, [20]);
      const sessionCreates = network.sessionCreates;
      const checksBefore = network.sessionChecks.length;
      network.verdict = verdict;
      h.emit("did-navigate", `${workspace}/c/456`, 403, "Forbidden");
      const newerPage = `${workspace}/c/789`;
      h.setUrl(newerPage);
      h.emit("did-navigate", newerPage, 200, "OK");
      const loadsBefore = structuredClone(h.calls.loadURL);
      await until(() => network.sessionCreates === sessionCreates + 1, "the session check");
      assert.equal(network.sessionChecks.length, checksBefore + 1);
      await network.sessionChecks.at(-1);
      assert.deepEqual(h.calls.loadFile, []);
      assert.deepEqual(h.calls.loadURL, loadsBefore);
      assert.equal(h.webContents.getURL(), newerPage);
      assert.deepEqual(h.overlay.shows, []);
      assert.equal(h.api.windows.get(h.win).origin, origin);
    });
  }

  it("keeps retrying off the VPN after the fast retries run out, then reconnects", async (t) => {
    const { h, network } = await connected(t, [20]);
    h.api.setReconnectSlowDelayMs(20);
    h.api.setBlockedHintDelayMs(20);
    h.emit("did-navigate", `${workspace}/c/456`, 200, "OK");
    network.verdict = "blocked";
    network.removeCookie();
    await until(() => h.overlay.hint !== null, "the reconnecting overlay");
    // Connect, the blocked renewal, the one fast retry, then slower ones past it.
    await until(() => network.sessionCreates >= 6, "retries past the fast schedule");
    assert.equal(h.overlay.hint, `${blocked}.`);
    assert.deepEqual(h.calls.loadFile, []);
    network.verdict = "allow";
    await until(() => h.calls.loadURL.length === 2, "the reconnect");
    assert.deepEqual(h.calls.loadURL.at(-1), [`${workspace}/c/456`]);
    assert.equal(h.overlay.hint, null);
    assert.deepEqual(h.calls.loadFile, []);
    assert.equal(network.browserSignIns, 0);
  });

  it("shows the blocked-network hint when the wait ends, between retries", async (t) => {
    const { h, network } = await connected(t, [60_000]);
    h.api.setBlockedHintDelayMs(30);
    network.verdict = "blocked";
    network.removeCookie();
    await until(() => h.overlay.hint !== null, "the reconnecting overlay");
    assert.equal(h.overlay.hint, "");
    await until(() => h.overlay.hint === `${blocked}.`, "the blocked-network hint");
    // Connect and the blocked renewal only: the next retry is a minute away.
    assert.equal(network.sessionCreates, 2);
    h.api.cancelReconnect(h.win);
  });

  it("drops the pending blocked-network hint once the reconnect succeeds", async (t) => {
    const { h, network } = await connected(t, [20]);
    h.api.setBlockedHintDelayMs(400);
    network.verdict = "blocked";
    network.removeCookie();
    await until(() => h.overlay.hint !== null, "the reconnecting overlay");
    network.verdict = "allow";
    await until(() => h.calls.loadURL.length === 2, "the reconnect");
    await wait(450);
    assert.equal(h.overlay.hint, null);
    assert.deepEqual(h.overlay.shows, [""]);
  });

  it("keeps retrying when Connect is clicked off the VPN, then reconnects", async (t) => {
    const { h, network } = await connected(t, [30, 30, 30]);
    h.api.registerIpc();
    network.verdict = "blocked";
    network.removeCookie();
    await until(() => h.overlay.hint !== null, "the reconnecting overlay");
    // Retries ran out: Cancel shows the setup page, where the user clicks Connect.
    h.overlay.cancel();
    await until(() => h.calls.loadFile.length === 1, "the setup page");

    const setupEvent = {
      sender: h.webContents,
      senderFrame: { url: `file://${h.api.SETUP_PAGE}` },
    };
    const result = await h.ipc.get("omnigent:set-server-url")(setupEvent, workspace, {
      requestId: "connect",
    });
    assert.equal(result.reconnecting, true);
    // Connect off the VPN puts the overlay over the setup page and restarts the loop,
    // saying right away that the network is blocked.
    assert.equal(h.overlay.hint, `${blocked}.`);
    const sinceConnect = h.overlay.shows.length - 1;
    assert.equal(h.calls.loadFile.length, 1);
    // The loop restarted: another blocked background attempt follows Connect.
    await until(() => network.sessionCreates === 4, "a blocked retry after Connect");
    await until(() => h.overlay.shows.length > sinceConnect + 1, "the retry's overlay");
    assert.deepEqual(new Set(h.overlay.shows.slice(sinceConnect)), new Set([`${blocked}.`]));

    network.verdict = "allow";
    await until(() => h.calls.loadURL.length === 2, "the reconnect");
    assert.deepEqual(h.calls.loadURL.at(-1), [workspace]);
    assert.equal(h.api.windows.get(h.win).origin, origin);
    assert.equal(h.overlay.hint, null);
    await wait(80);
    assert.equal(network.sessionCreates, 5);
    assert.deepEqual(
      h.calls.auth.map((call) => call[2].interactive),
      [false, false, true, false, false],
    );
    assert.equal(network.browserSignIns, 0);
  });

  // The organization-provided server: an account URL naming the workspace sign-in lands on.
  const accountPick = "https://spog.cloud.databricks.com/?o=123";
  async function accountPickHarness(t) {
    const network = createWorkspaceNetwork(origin, {
      oauth: {
        // Tokens are stored per workspace, never under the account origin.
        getValidStoredToken: async (tokenOrigin) => {
          if (tokenOrigin === origin) return "token";
          throw Object.assign(new Error("no stored token"), { errorCode: "NO_STORED_TOKEN" });
        },
      },
    });
    const h = loadNavigationHarness({
      serverUrl: workspace,
      databricksMode: "browser",
      internalFeatures: true,
      network,
    });
    t.after(h.cleanup);
    // An earlier Connect to the pick landed on this workspace.
    fs.writeFileSync(h.settingsPath, JSON.stringify({ server_labels: { [origin]: accountPick } }));
    h.api.registerIpc();
    const connect = () =>
      h.ipc.get("omnigent:set-server-url")(
        { sender: h.webContents, senderFrame: { url: `file://${h.api.SETUP_PAGE}` } },
        accountPick,
        { requestId: "connect" },
      );
    return { h, network, connect };
  }

  it("connects an account URL to the workspace it reached before, without the browser", async (t) => {
    const { h, network, connect } = await accountPickHarness(t);
    assert.equal((await connect()).reconnecting, undefined);
    assert.equal(network.browserSignIns, 0);
    assert.deepEqual(h.calls.loadURL, [[workspace]]);
    assert.equal(h.api.windows.get(h.win).origin, origin);
    // Relaunch restores the workspace, where the sign-in is stored.
    assert.equal(JSON.parse(fs.readFileSync(h.settingsPath, "utf8")).server_url, workspace);
  });

  it("reconnects an account URL's workspace once the VPN is back", async (t) => {
    const { h, network, connect } = await accountPickHarness(t);
    h.api.setReconnectDelaysMs([20]);
    h.api.setReconnectSlowDelayMs(20);
    network.verdict = "blocked";
    assert.equal((await connect()).reconnecting, true);
    assert.equal(h.overlay.hint, `${blocked}.`);
    await until(() => network.sessionCreates === 2, "a blocked retry");
    network.verdict = "allow";
    await until(() => h.calls.loadURL.length === 1, "the reconnect");
    assert.deepEqual(h.calls.loadURL, [[workspace]]);
    assert.equal(h.overlay.hint, null);
    assert.equal(network.browserSignIns, 0);
  });

  it("does not retry an account URL whose workspace listing failed", async (t) => {
    const accountUrl = "https://spog.cloud.databricks.com/";
    const accountOrigin = new URL(accountUrl).origin;
    const network = createWorkspaceNetwork(accountOrigin, {
      oauth: {
        // Tokens are stored per workspace, never under the account origin.
        getValidStoredToken: async () => {
          throw Object.assign(new Error("no stored token"), { errorCode: "NO_STORED_TOKEN" });
        },
        runInteractiveLogin: async () => ({
          tokens: { access_token: "token" },
          issuerOrigin: accountOrigin,
        }),
      },
      account: {
        parseAccountFromToken: () => ({ accountOrigin, accountId: "account" }),
        listRunningWorkspaces: async () => {
          throw new TypeError("fetch failed");
        },
      },
    });
    const h = loadNavigationHarness({ serverUrl: accountUrl, databricksMode: "browser", network });
    t.after(h.cleanup);
    h.api.setReconnectDelaysMs([20]);
    await assert.rejects(
      h.api.loadServerUrl(h.win, accountUrl, undefined, { interactive: true }),
      /fetch failed/,
    );
    await until(() => h.calls.loadFile.length === 1, "the setup page");
    assert.deepEqual(shown(h), {
      error: "Couldn't reach Databricks. Check your network connection, then click Connect.",
      url: accountUrl,
    });
    await wait(60);
    assert.equal(h.calls.auth.length, 1);
    assert.equal(h.calls.loadFile.length, 1);
  });

  it("does not retry a session-create 403 that is not the IP access list", async (t) => {
    const { h, network } = await connected(t, [20]);
    network.verdict = "forbidden";
    network.removeCookie();
    await until(() => h.calls.loadFile.length === 1, "the setup page");
    assert.deepEqual(shown(h), {
      error: "Couldn't sign in to Databricks. Please try again.",
      url: workspace,
    });
    await wait(60);
    assert.equal(network.sessionCreates, 2);
    assert.equal(h.calls.loadURL.length, 1);
    assert.equal(network.browserSignIns, 0);
  });
});

// pinWindow is the one chokepoint every "leave this server" path routes through
// (Connect to new server, Change Server…, switch-server, did-fail-load fallback).
// Those navigations tear down the renderer WITHOUT running BrowserPane's unmount
// detach, so pinWindow must close the window's browser registry when the origin
// changes — else the native WebContentsView dangles over the setup/welcome page.
describe("browser-view teardown on server change (src/main.js)", () => {
  it("advertises Arca preview recovery to version-skewed server UI", async (t) => {
    const serverUrl = "https://account.databricks.com/omnigent?o=123";
    const h = loadNavigationHarness({ serverUrl, internalFeatures: true });
    t.after(h.cleanup);
    h.api.registerIpc();

    assert.deepEqual(
      JSON.parse(
        JSON.stringify(
          await h.ipc.get("omnigent:get-desktop-features")({
            sender: h.webContents,
            senderFrame: { url: serverUrl },
          }),
        ),
      ),
      {
        databricksInternalFeatures: true,
        canExtendArca: true,
        canRefreshDbcert: true,
        arcaPreviewRecovery: true,
        // Managed-feature fixtures simulate macOS on every test host.
        chromeCookieImport: true,
        sshLocalhostPreview: true,
        trustedRemoteLocalhostPreview: true,
        floatingComposer: true,
        floatingComposerShortcut: true,
        terminalLocalPaths: { version: 1 },
      },
    );
  });

  it("points old renderers at their visible Run on Arca action", async (t) => {
    for (const [serverUrl, internalFeatures, expected] of [
      ["https://account.databricks.com/omnigent?o=123", true, true],
      ["https://account.databricks.com/omnigent?o=123", false, false],
      ["https://public.example", true, false],
    ]) {
      const h = loadNavigationHarness({ serverUrl, internalFeatures });
      t.after(h.cleanup);
      h.api.registerIpc();
      const hint = h.browserIpcDeps().getAgentNavigationHintForEvent;
      const event = { sender: h.webContents, senderFrame: { url: serverUrl } };
      for (const url of ["http://localhost:5173", "https://127.0.0.1", "http://[::1]"]) {
        if (expected) {
          assert.match(hint(event, url), /New session > Host > Run on Arca/);
        } else {
          assert.equal(hint(event, url), null);
        }
      }
      for (const url of ["https://example.com", "http://10.0.0.1", "file://localhost/x", "bad"]) {
        assert.equal(hint(event, url), null);
      }
    }
  });

  it("uses captured Arca identity for the sender's workspace and revokes a changed context", async (t) => {
    const { arcaTarget } = require("../src/arcaIdentity");
    const serverUrl = "https://account.databricks.com/omnigent?o=123";
    const hostId = "a".repeat(32);
    const h = loadNavigationHarness({
      serverUrl,
      internalFeatures: true,
      arcaResult: {
        ok: true,
        alreadyRunning: true,
        identity: { serverUrl: arcaTarget(serverUrl), hostId },
      },
    });
    t.after(h.cleanup);
    h.api.registerIpc();
    const registry = h.api.createBrowserRegistryForWindow(h.win);
    h.api.windows.get(h.win).browserRegistry = registry;
    const context = h
      .browserIpcDeps()
      .getAgentContextForEvent({ sender: h.webContents }, { sourceHostId: hostId });
    const eligible = h.browserRegistryDeps().allowsLocalhost;
    const hint = h.browserIpcDeps().getAgentNavigationHintForEvent;
    assert.equal(eligible(context), false);
    const event = { sender: h.webContents, senderFrame: { url: serverUrl } };
    assert.match(hint(event, "http://localhost"), /New session > Host > Run on Arca/);
    assert.match(
      hint(event, "https://spog.dev.localhost:23090/one"),
      /New session > Host > Run on Arca/,
    );
    assert.equal(hint(event, "http://lvh.me"), null, "public aliases get no Arca hint");
    await h.api.startArcaHostConnect(serverUrl).promise;
    assert.equal(eligible(context), true);
    assert.equal(hint(event, "http://localhost"), null);
    assert.equal(eligible({ ...context, sourceHostId: "b".repeat(32) }), false);
    h.api.setWindowServerUrl(h.win, serverUrl.replace("123", "456"));
    assert.deepEqual(h.browserRegistryCalls.closeAll, ["server-changed"]);
    assert.equal(eligible(context), false);
    assert.equal(
      eligible(
        h
          .browserIpcDeps()
          .getAgentContextForEvent({ sender: h.webContents }, { sourceHostId: hostId }),
      ),
      false,
    );
  });

  it("uses consent to recapture a source host that differs from the remembered host", async (t) => {
    const { arcaTarget } = require("../src/arcaIdentity");
    const serverUrl = "https://account.databricks.com/omnigent?o=123";
    const hostId = "a".repeat(32);
    const h = loadNavigationHarness({
      serverUrl,
      internalFeatures: true,
      arcaPath: "/usr/local/bin/arca",
      arcaConsentResult: { ok: true },
      arcaResult: {
        ok: true,
        alreadyRunning: true,
        identity: { serverUrl: arcaTarget(serverUrl), hostId: "b".repeat(32) },
      },
    });
    t.after(h.cleanup);
    h.api.registerIpc();
    const deps = h.browserIpcDeps();
    const event = { sender: h.webContents, senderFrame: { url: serverUrl } };

    fs.writeFileSync(h.settingsPath, JSON.stringify({ arca_auto_connect: true }));
    assert.equal(
      await deps.recoverAgentNavigationForEvent(
        event,
        "http://localhost:5173",
        "b".repeat(32),
        hostId,
        true,
      ),
      false,
    );
    assert.equal(h.calls.arcaConsentRuns.length, 1);
    await until(() => h.calls.arcaConnects.length === 1, "consented identity recapture");
    await until(
      () =>
        deps.getAgentNavigationHintForEvent(
          event,
          "http://localhost:5173",
          "b".repeat(32),
          hostId,
          true,
        ) === null,
      "captured source identity",
    );
  });

  for (const [name, sourceIsArcaHost] of [
    ["a sandbox source", false],
    ["an older renderer without the flag", undefined],
  ]) {
    it(`does not offer mismatch recovery for ${name}`, async (t) => {
      const serverUrl = "https://account.databricks.com/omnigent?o=123";
      const rememberedHostId = "a".repeat(32);
      const sourceHostId = "b".repeat(32);
      const h = loadNavigationHarness({
        serverUrl,
        internalFeatures: true,
        arcaPath: "/usr/local/bin/arca",
        arcaConsentResult: { ok: true },
      });
      t.after(h.cleanup);
      h.api.registerIpc();
      const deps = h.browserIpcDeps();
      const event = { sender: h.webContents, senderFrame: { url: serverUrl } };

      assert.equal(
        await deps.recoverAgentNavigationForEvent(
          event,
          "http://localhost:5173",
          sourceHostId,
          rememberedHostId,
          sourceIsArcaHost,
        ),
        false,
      );
      assert.deepEqual(h.calls.arcaConsentRuns, []);
      assert.deepEqual(h.calls.arcaConnects, []);
      assert.match(
        deps.getAgentNavigationHintForEvent(
          event,
          "http://localhost:5173",
          sourceHostId,
          rememberedHostId,
          sourceIsArcaHost,
        ),
        /can't be verified as Arca/,
      );
      h.electron.dialog.showMessageBox = async () => ({ response: 1 });
      assert.equal(
        await deps.requestTrustedRemoteHostForEvent(event, "http://localhost:5173", {
          sourceHostId,
          sessionHostProtocol: 1,
          trustedRemotePreviewProtocol: 1,
        }),
        true,
        "a managed sandbox can still use explicit trust",
      );
    });
  }

  it("does not run recovery without a source-session host", async (t) => {
    const serverUrl = "https://account.databricks.com/omnigent?o=123";
    const hostId = "a".repeat(32);
    const h = loadNavigationHarness({
      serverUrl,
      internalFeatures: true,
      arcaPath: "/usr/local/bin/arca",
      arcaConsentResult: { ok: true },
    });
    t.after(h.cleanup);
    h.api.registerIpc();
    const deps = h.browserIpcDeps();
    const event = { sender: h.webContents, senderFrame: { url: serverUrl } };

    assert.equal(
      await deps.recoverAgentNavigationForEvent(event, "http://localhost:5173", null, hostId),
      false,
    );
    assert.deepEqual(h.calls.arcaConsentRuns, []);
    assert.match(
      deps.getAgentNavigationHintForEvent(event, "http://localhost:5173", null, hostId),
      /can't be verified as Arca/,
    );
  });

  it("returns immediately and shares one consent prompt across agent retries", async (t) => {
    const serverUrl = "https://account.databricks.com/omnigent?o=123";
    const resolvedOrigin = "https://accounts.cloud.databricks.com";
    const hostId = "a".repeat(32);
    let settleConsent;
    const consent = new Promise((resolve) => {
      settleConsent = resolve;
    });
    const h = loadNavigationHarness({
      serverUrl,
      databricksMode: "browser",
      ensureSession: async () => resolvedOrigin,
      internalFeatures: true,
      arcaPath: "/usr/local/bin/arca",
      arcaConsentResult: () => consent,
    });
    t.after(h.cleanup);
    h.api.registerIpc();
    const resolvedUrl = await h.api.loadServerUrl(h.win, serverUrl);
    assert.equal(resolvedUrl, `${resolvedOrigin}/omnigent`);
    assert.notEqual(resolvedUrl, serverUrl);
    const deps = h.browserIpcDeps();
    let recoveryRequested = false;
    const recover = (...args) =>
      deps.recoverAgentNavigationForEvent(...args, undefined, () => {
        recoveryRequested = true;
      });
    const hint = deps.getAgentNavigationHintForEvent;
    const event = { sender: h.webContents, senderFrame: { url: resolvedUrl } };
    let previewPrompts = 0;
    h.electron.dialog.showMessageBox = async () => {
      previewPrompts++;
      return { response: 0 };
    };

    assert.equal(await recover(event, "http://localhost:5173", hostId, hostId), false);
    assert.equal(
      await deps.requestPreviewHostForEvent(event, "http://localhost:5173", {
        sourceHostId: hostId,
        sourceSshTarget: "devbox",
        sessionHostProtocol: 1,
        sshPreviewProtocol: 1,
      }),
      false,
    );
    assert.equal(previewPrompts, 0, "pending reconnect consent must not start another prompt");
    assert.equal(recoveryRequested, true);
    assert.equal(h.calls.arcaConsentRuns.length, 1);
    assert.equal(h.calls.arcaConsentRuns[0].serverUrl, serverUrl);
    assert.equal(h.calls.arcaConsentRuns[0].options.reason, "preview-reconnect");
    assert.deepEqual(h.calls.arcaConnects, []);
    assert.match(hint(event, "http://localhost:5173", hostId, hostId), /Finish the Arca reconnect/);
    assert.equal(await recover(event, "http://localhost:5173", hostId, hostId), false);
    assert.equal(h.calls.arcaConsentRuns.length, 1);
    settleConsent({ ok: false, canceled: true });
    await until(
      () => /declined/.test(hint(event, "http://localhost:5173", hostId, hostId)),
      "decline cooldown hint",
    );
    recoveryRequested = false;
    assert.equal(await recover(event, "http://localhost:5173", hostId, hostId), false);
    assert.equal(
      recoveryRequested,
      true,
      "a declined recovery still suppresses another trust prompt",
    );
    assert.equal(h.calls.arcaConsentRuns.length, 1);
  });

  it("keeps opted-in preview recovery silent", async (t) => {
    const { arcaTarget } = require("../src/arcaIdentity");
    const serverUrl = "https://account.databricks.com/omnigent?o=123";
    const hostId = "a".repeat(32);
    const h = loadNavigationHarness({
      serverUrl,
      internalFeatures: true,
      arcaPath: "/usr/local/bin/arca",
      arcaConsentResult: { ok: false, canceled: true },
      arcaResult: {
        ok: true,
        alreadyRunning: true,
        identity: { serverUrl: arcaTarget(serverUrl), hostId },
      },
    });
    t.after(h.cleanup);
    fs.writeFileSync(h.settingsPath, JSON.stringify({ arca_auto_connect: true }));
    h.api.registerIpc();
    const event = { sender: h.webContents, senderFrame: { url: serverUrl } };

    assert.equal(
      await h
        .browserIpcDeps()
        .recoverAgentNavigationForEvent(event, "http://localhost:5173", hostId, hostId),
      true,
    );
    assert.deepEqual(h.calls.arcaConsentRuns, []);
    assert.deepEqual(h.calls.arcaConnects, [serverUrl]);
  });

  it("retries a failed launch-time connect during opted-in preview recovery", async (t) => {
    const { arcaTarget } = require("../src/arcaIdentity");
    const serverUrl = "https://account.databricks.com/omnigent?o=123";
    const hostId = "a".repeat(32);
    let attempts = 0;
    const h = loadNavigationHarness({
      serverUrl,
      databricksMode: "browser",
      internalFeatures: true,
      arcaPath: "/usr/local/bin/arca",
      arcaResult: () =>
        ++attempts === 1
          ? { ok: false, error: "temporary failure" }
          : { ok: true, identity: { serverUrl: arcaTarget(serverUrl), hostId } },
    });
    t.after(h.cleanup);
    fs.writeFileSync(h.settingsPath, JSON.stringify({ arca_auto_connect: true }));
    await h.api.loadServerUrl(h.win, serverUrl);
    await until(() => h.calls.arcaConnects.length === 1, "failed launch-time connect");
    h.api.registerIpc();
    const event = { sender: h.webContents, senderFrame: { url: serverUrl } };

    assert.equal(
      await h
        .browserIpcDeps()
        .recoverAgentNavigationForEvent(event, "http://localhost:5173", hostId, hostId),
      true,
    );
    assert.deepEqual(h.calls.arcaConnects, [serverUrl, serverUrl]);
  });

  it("denies opted-in recovery when the captured identity is for another host", async (t) => {
    const { arcaTarget } = require("../src/arcaIdentity");
    const serverUrl = "https://account.databricks.com/omnigent?o=123";
    const hostId = "a".repeat(32);
    const h = loadNavigationHarness({
      serverUrl,
      internalFeatures: true,
      arcaPath: "/usr/local/bin/arca",
      arcaResult: {
        ok: true,
        identity: { serverUrl: arcaTarget(serverUrl), hostId: "b".repeat(32) },
      },
    });
    t.after(h.cleanup);
    fs.writeFileSync(h.settingsPath, JSON.stringify({ arca_auto_connect: true }));
    h.api.registerIpc();
    const event = { sender: h.webContents, senderFrame: { url: serverUrl } };

    assert.equal(
      await h
        .browserIpcDeps()
        .recoverAgentNavigationForEvent(event, "http://localhost:5173", hostId, hostId),
      false,
    );
    assert.deepEqual(h.calls.arcaConsentRuns, []);
    assert.deepEqual(h.calls.arcaConnects, [serverUrl]);
  });

  it("captures consented recovery in the background for the agent's next retry", async (t) => {
    const { arcaTarget } = require("../src/arcaIdentity");
    const serverUrl = "https://account.databricks.com/omnigent?o=123";
    const hostId = "a".repeat(32);
    const h = loadNavigationHarness({
      serverUrl,
      internalFeatures: true,
      arcaPath: "/usr/local/bin/arca",
      arcaConsentResult: { ok: true },
      arcaResult: {
        ok: true,
        identity: { serverUrl: arcaTarget(serverUrl), hostId },
      },
    });
    t.after(h.cleanup);
    h.api.registerIpc();
    const event = { sender: h.webContents, senderFrame: { url: serverUrl } };

    const deps = h.browserIpcDeps();
    assert.equal(
      await deps.recoverAgentNavigationForEvent(event, "http://localhost:5173", hostId, hostId),
      false,
    );
    assert.equal(h.calls.arcaConsentRuns.length, 1);
    assert.equal(h.calls.arcaConsentRuns[0].serverUrl, serverUrl);
    assert.equal(h.calls.arcaConsentRuns[0].options.reason, "preview-reconnect");
    await until(() => h.calls.arcaConnects.length === 1, "consented recovery run");
    assert.deepEqual(h.calls.arcaSetups, []);
    await until(
      () =>
        deps.getAgentNavigationHintForEvent(event, "http://localhost:5173", hostId, hostId) ===
        null,
      "captured Arca identity",
    );
  });

  it("allows another consent attempt after a failed run", async (t) => {
    const serverUrl = "https://account.databricks.com/omnigent?o=123";
    const hostId = "a".repeat(32);
    let attempts = 0;
    const h = loadNavigationHarness({
      serverUrl,
      internalFeatures: true,
      arcaPath: "/usr/local/bin/arca",
      arcaConsentResult: { ok: true },
      arcaResult: () => ({ ok: false, error: `failed ${++attempts}` }),
    });
    t.after(h.cleanup);
    h.api.registerIpc();
    const deps = h.browserIpcDeps();
    const event = { sender: h.webContents, senderFrame: { url: serverUrl } };
    const recover = () =>
      deps.recoverAgentNavigationForEvent(event, "http://localhost:5173", hostId, hostId);

    assert.equal(await recover(), false);
    await until(() => h.calls.arcaConnects.length === 1, "first failed recovery");
    await until(
      () =>
        !/Finish the Arca reconnect/.test(
          deps.getAgentNavigationHintForEvent(event, "http://localhost:5173", hostId, hostId),
        ),
      "first recovery settlement",
    );
    assert.equal(await recover(), false);
    await until(() => h.calls.arcaConnects.length === 2, "second failed recovery");
    assert.equal(h.calls.arcaConsentRuns.length, 2);
  });

  it("closes the window's browserRegistry when pinWindow changes origin", () => {
    assert.match(
      liveCode,
      /function pinWindow\(win,\s*origin,\s*attemptToKeep\)\s*\{[\s\S]{0,700}browserRegistry\?\.closeAll\(/,
      [
        "pinWindow no longer closes the window's embedded-browser views when the",
        "origin changes. Leaving a server (Connect to new server / Change Server / switch)",
        "navigates the window away and tears down the renderer WITHOUT running",
        "BrowserPane's unmount detach, so the native WebContentsView keeps painting over",
        "the setup/welcome page. Restore the closeAll call in pinWindow.",
      ].join(" "),
    );
  });

  it("guards the teardown so the initial cold-connect pin doesn't fire it", () => {
    assert.match(
      liveCode,
      /function pinWindow\(win,\s*origin,\s*attemptToKeep\)\s*\{[\s\S]{0,700}state\.origin\s*!=\s*null[\s\S]{0,120}browserRegistry\?\.closeAll\(/,
      [
        "The closeAll in pinWindow is no longer guarded on a prior origin. Without the",
        "state.origin != null guard the initial pin (setup→first connect) would try to",
        "close a registry with nothing open. Keep the guard.",
      ].join(" "),
    );
  });
});

// The shell window's context menu is the ONLY copy affordance for an image the
// SPA previews (the desktop shell owns the right-click menu; there is no
// browser-native fallback). Without an image branch, right-clicking a previewed
// PNG popped no menu at all, so the image could not be copied.
describe("shell window context menu — images", () => {
  const baseParams = {
    misspelledWord: "",
    dictionarySuggestions: [],
    linkURL: "",
    isEditable: false,
    selectionText: "",
    mediaType: "none",
    hasImageContents: false,
    x: 0,
    y: 0,
  };

  function makeMenuHarness() {
    const harness = loadNavigationHarness({ registerFallbacks: false });
    harness.api.attachContextMenu(harness.win);
    return harness;
  }

  it("pops a menu with Copy Image over an image and copies at the click point", () => {
    const harness = makeMenuHarness();
    try {
      harness.emit("context-menu", {
        ...baseParams,
        mediaType: "image",
        hasImageContents: true,
        x: 40,
        y: 50,
      });
      assert.equal(harness.menuBuilds.length, 1, "an image right-click must pop a menu");
      const labels = harness.menuBuilds[0].map((item) => item.label || item.type);
      assert.ok(
        labels.some((label) => /copy image/i.test(String(label))),
        `the menu over an image must offer a copy-image item (got: ${labels.join(", ")})`,
      );
      harness.menuBuilds[0].find((item) => item.label === "Copy Image").click();
      assert.deepEqual(harness.copyImageCalls, [[40, 50]]);
    } finally {
      harness.cleanup();
    }
  });

  it("keeps link items ahead of Copy Image for a linked image", () => {
    const harness = makeMenuHarness();
    try {
      harness.emit("context-menu", {
        ...baseParams,
        linkURL: "https://example.com/page",
        mediaType: "image",
        hasImageContents: true,
        x: 1,
        y: 2,
      });
      assert.equal(harness.menuBuilds.length, 1);
      // Spread into a host-realm array: the template was built inside the vm
      // context, and deepEqual rejects cross-realm Array prototypes.
      assert.deepEqual(
        [...harness.menuBuilds[0].map((item) => item.label || item.type)],
        ["Copy Link Address", "separator", "Copy Image"],
      );
    } finally {
      harness.cleanup();
    }
  });

  it("pops no menu for an image with no contents to copy", () => {
    const harness = makeMenuHarness();
    try {
      harness.emit("context-menu", { ...baseParams, mediaType: "image" });
      assert.equal(harness.menuBuilds.length, 0, "a broken image has nothing to copy");
    } finally {
      harness.cleanup();
    }
  });

  it("still pops nothing over dead space", () => {
    const harness = makeMenuHarness();
    try {
      harness.emit("context-menu", { ...baseParams });
      assert.equal(harness.menuBuilds.length, 0);
    } finally {
      harness.cleanup();
    }
  });
});

describe("onboarding runner IPC", () => {
  const server = "https://host.example/ml/omnigents";
  const setupFrame = (h) => ({ url: `file://${h.api.SETUP_PAGE}` });
  // main.js runs in its own VM context: compare its values structurally, and
  // match its errors by name (their classes differ from this realm's).
  const plain = (value) => JSON.parse(JSON.stringify(value));
  const typeError = { name: "TypeError" };
  // A setup-page sender that can be closed mid-request.
  function setupSender() {
    let destroyed = false;
    const events = new EventEmitter();
    return {
      send() {},
      once: (name, listener) => events.once(name, listener),
      removeListener: (name, listener) => events.removeListener(name, listener),
      isDestroyed: () => destroyed,
      destroy: () => {
        destroyed = true;
        events.emit("destroyed");
      },
    };
  }
  function harness(t, options) {
    const h = loadNavigationHarness({ serverUrl: server, ...options });
    t.after(h.cleanup);
    h.api.registerIpc();
    return h;
  }

  it("serves only the setup page, and rejects bad input", async (t) => {
    const h = harness(t);
    const connect = h.ipc.get("omnigent:connect-runner");
    const sender = setupSender();
    await assert.rejects(
      connect({ sender, senderFrame: { url: server } }, server, "local"),
      /only available to the setup page/,
    );
    await assert.rejects(
      connect({ sender, senderFrame: setupFrame(h) }, server, "sandbox"),
      typeError,
    );
    await assert.rejects(connect({ sender, senderFrame: setupFrame(h) }, 42, "local"), typeError);
    assert.throws(
      () => h.ipc.get("omnigent:get-runner-options")({ senderFrame: { url: server } }, server),
      /only available to the setup page/,
    );
  });

  it("offers no remote environment without the managed features flag, and refuses to connect one", async (t) => {
    const h = harness(t);
    const event = { sender: setupSender(), senderFrame: setupFrame(h) };
    assert.deepEqual(plain(h.ipc.get("omnigent:get-runner-options")(event, server)), {
      remote: false,
      bundledCli: false,
    });
    const result = await h.ipc.get("omnigent:connect-runner")(event, server, "remote");
    assert.equal(result.ok, false);
    assert.match(result.error, /isn't available/);
  });

  it("names the missing launcher when this laptop has no host CLI", async (t) => {
    const h = harness(t);
    const event = { sender: setupSender(), senderFrame: setupFrame(h) };
    const result = await h.ipc.get("omnigent:connect-runner")(event, server, "local");
    assert.equal(result.ok, false);
    assert.equal(result.errorMessage, "The omnigent CLI was not found.");
    assert.equal(result.errorAction, "Install it or set its path.");
    assert.equal(result.error, `${result.errorMessage} ${result.errorAction}`);
  });

  it("Cancel stops a pending laptop sign-in without connecting the host", async (t) => {
    let signal;
    let hostConnected = false;
    const h = harness(t, {
      cliPath: "/usr/local/bin/omnigent",
      hostConnectResult: () => {
        hostConnected = true;
        return { ok: true };
      },
      serverAuthResult: (_cli, _url, options) => {
        ({ signal } = options);
        return new Promise((resolve) => {
          signal.addEventListener("abort", () => resolve({ ok: false, canceled: true }));
        });
      },
    });
    const sender = setupSender();
    const event = { sender, senderFrame: setupFrame(h) };
    const connecting = h.ipc.get("omnigent:connect-runner")(event, server, "local");
    await until(() => signal !== undefined, "sign-in started");

    assert.equal(await h.ipc.get("omnigent:cancel-runner-connect")(event), true);

    assert.deepEqual(plain(await connecting), { ok: false, canceled: true });
    assert.equal(signal.aborted, true);
    assert.equal(hostConnected, false);
    // Nothing left to cancel once it has finished.
    assert.equal(await h.ipc.get("omnigent:cancel-runner-connect")(event), false);
    assert.throws(
      () => h.ipc.get("omnigent:cancel-runner-connect")({ sender, senderFrame: { url: server } }),
      /only available to the setup page/,
    );
  });

  it("Cancel right after the request starts stops it before it signs in or connects the host", async (t) => {
    let authCalls = 0;
    let hostConnected = false;
    const h = harness(t, {
      cliPath: "/usr/local/bin/omnigent",
      hostConnectResult: () => {
        hostConnected = true;
        return { ok: true };
      },
      serverAuthResult: () => {
        authCalls += 1;
        return { ok: true };
      },
    });
    const event = { sender: setupSender(), senderFrame: setupFrame(h) };
    const connecting = h.ipc.get("omnigent:connect-runner")(event, server, "local");

    // Before the target resolves: the attempt is already registered.
    assert.equal(h.ipc.get("omnigent:cancel-runner-connect")(event), true);

    assert.deepEqual(plain(await connecting), { ok: false, canceled: true });
    assert.equal(authCalls, 0);
    assert.equal(hostConnected, false);
  });

  it("closing the window stops a pending sign-in without connecting the host", async (t) => {
    let signal;
    let hostConnected = false;
    const h = harness(t, {
      cliPath: "/usr/local/bin/omnigent",
      hostConnectResult: () => {
        hostConnected = true;
        return { ok: true };
      },
      serverAuthResult: (_cli, _url, options) => {
        ({ signal } = options);
        return new Promise((resolve) => {
          signal.addEventListener("abort", () => resolve({ ok: false, canceled: true }));
        });
      },
    });
    const sender = setupSender();
    const connecting = h.ipc.get("omnigent:connect-runner")(
      { sender, senderFrame: setupFrame(h) },
      server,
      "local",
    );
    await until(() => signal !== undefined, "sign-in started");

    sender.destroy();

    assert.deepEqual(plain(await connecting), { ok: false, canceled: true });
    assert.equal(signal.aborted, true);
    assert.equal(hostConnected, false);
  });

  it("a newer attempt stops the previous one from the same window", async (t) => {
    const signals = [];
    const h = harness(t, {
      cliPath: "/usr/local/bin/omnigent",
      serverAuthResult: (_cli, _url, options) => {
        signals.push(options.signal);
        if (signals.length > 1) return { ok: true };
        return new Promise((resolve) => {
          options.signal.addEventListener("abort", () => resolve({ ok: false, canceled: true }));
        });
      },
    });
    const event = { sender: setupSender(), senderFrame: setupFrame(h) };
    const first = h.ipc.get("omnigent:connect-runner")(event, server, "local");
    await until(() => signals.length === 1, "first sign-in started");

    const second = await h.ipc.get("omnigent:connect-runner")(event, server, "local");

    assert.deepEqual(plain(await first), { ok: false, canceled: true });
    assert.equal(signals[0].aborted, true);
    assert.equal(second.ok, true);
  });

  it("a cancel that lands during the host connect isn't recorded as a connected laptop", async (t) => {
    let cancel;
    const h = harness(t, {
      cliPath: "/usr/local/bin/omnigent",
      hostConnectResult: () => {
        cancel();
        return { ok: true };
      },
    });
    const event = { sender: setupSender(), senderFrame: setupFrame(h) };
    cancel = () => h.ipc.get("omnigent:cancel-runner-connect")(event);

    const result = await h.ipc.get("omnigent:connect-runner")(event, server, "local");

    assert.deepEqual(plain(result), { ok: false, canceled: true });
    const saved = fs.existsSync(h.settingsPath)
      ? JSON.parse(fs.readFileSync(h.settingsPath, "utf8"))
      : {};
    assert.equal(saved.onboarding_runner, undefined);
  });

  it("passes separate authentication message and action fields to the setup page", async (t) => {
    const errorMessage = "Sign-in to https://host.example/ml/omnigents didn't complete.";
    const errorAction = "Finish signing in and try again.";
    const legacyError = `${errorMessage} ${errorAction}`;
    const h = harness(t, {
      cliPath: "/usr/local/bin/omnigent",
      serverAuthResult: { ok: false, error: legacyError, errorMessage, errorAction },
    });
    const event = { sender: setupSender(), senderFrame: setupFrame(h) };

    const result = await h.ipc.get("omnigent:connect-runner")(event, server, "local");

    assert.deepEqual(plain(result), { ok: false, error: legacyError, errorMessage, errorAction });
  });

  // Remote runs on a managed server behind the managed features flag; local uses a laptop CLI.
  const managedServer = "https://workspace.cloud.databricks.com/omnigent";
  const connectCases = [
    [
      "remote",
      managedServer,
      { internalFeatures: true, arcaPath: "/usr/local/bin/arca" },
      (ok) => ({ arcaResult: { ok } }),
    ],
    [
      "local",
      server,
      { cliPath: "/usr/local/bin/omnigent" },
      (ok) => ({ hostConnectResult: { ok } }),
    ],
  ];
  for (const [runner, url, options, result] of connectCases) {
    it(`records a ${runner} runner only after its connect succeeds`, async (t) => {
      const recorded = (h) => JSON.parse(fs.readFileSync(h.settingsPath, "utf8")).onboarding_runner;
      const failed = harness(t, { ...options, ...result(false) });
      const event = (h) => ({ sender: setupSender(), senderFrame: setupFrame(h) });
      assert.equal(
        (await failed.ipc.get("omnigent:connect-runner")(event(failed), url, runner)).ok,
        false,
      );
      assert.equal(fs.existsSync(failed.settingsPath) ? recorded(failed) : undefined, undefined);
      const connected = harness(t, { ...options, ...result(true) });
      assert.equal(
        (await connected.ipc.get("omnigent:connect-runner")(event(connected), url, runner)).ok,
        true,
      );
      assert.equal(recorded(connected).runner, runner);
      assert.equal(recorded(connected).origin, new URL(url).origin);
    });
  }

  for (const runner of ["local", "remote"]) {
    it(`starts nothing for a ${runner} runner once setup closes during URL resolution`, async (t) => {
      let resolveTarget;
      const h = harness(t, {
        expandWorkspace: () =>
          new Promise((resolve) => {
            resolveTarget = resolve;
          }),
      });
      const sender = setupSender();
      const pending = h.ipc.get("omnigent:connect-runner")(
        { sender, senderFrame: setupFrame(h) },
        server,
        runner,
      );
      sender.destroy();
      resolveTarget(server);
      assert.deepEqual(plain(await pending), { ok: false, canceled: true });
    });
  }

  describe("handing the runner to the server page", () => {
    const pageEvent = (h) => ({ sender: h.webContents, senderFrame: { url: server } });
    const settings = (h) => JSON.parse(fs.readFileSync(h.settingsPath, "utf8"));
    const record = (h, entry) =>
      fs.writeFileSync(h.settingsPath, JSON.stringify({ onboarding_runner: entry }));

    it("hands a fresh choice to its own server once", (t) => {
      const h = harness(t);
      record(h, { origin: new URL(server).origin, runner: "remote", at: Date.now() });
      const take = h.ipc.get("omnigent:take-onboarding-runner");
      assert.equal(take(pageEvent(h)), "remote");
      assert.equal(settings(h).onboarding_runner, undefined);
      assert.equal(take(pageEvent(h)), null);
    });

    it("keeps another server's choice, and drops a stale one", (t) => {
      const h = harness(t);
      const take = h.ipc.get("omnigent:take-onboarding-runner");
      record(h, { origin: "https://other.example", runner: "local", at: Date.now() });
      assert.equal(take(pageEvent(h)), null);
      assert.equal(settings(h).onboarding_runner.origin, "https://other.example");

      record(h, {
        origin: new URL(server).origin,
        runner: "local",
        at: Date.now() - 60 * 60 * 1000,
      });
      assert.equal(take(pageEvent(h)), null);
      assert.equal(settings(h).onboarding_runner, undefined);
    });
  });
});

it("keeps native feedback through cold authentication and the server document load", async (t) => {
  const tick = () =>
    new Promise((resolve) => {
      setImmediate(resolve);
    });
  let finishAuth, finishLoad;
  const auth = new Promise((resolve) => {
    finishAuth = resolve;
  });
  const load = new Promise((resolve) => {
    finishLoad = resolve;
  });
  const target = "https://workspace.cloud.databricks.com/omnigent";
  const h = loadNavigationHarness({
    serverUrl: target,
    databricksMode: "browser",
    ensureSession: () => auth,
    loadServer: () => load,
  });
  t.after(h.cleanup);
  const pending = h.api.loadServerUrl(h.win, target);
  await tick();
  assert.equal(h.calls.loading.at(-1).label, "Signing in…");
  assert.equal(h.calls.loadURL.length, 0);
  finishAuth(new URL(target).origin);
  await tick();
  assert.equal(h.calls.loading.at(-1).label, "Opening Omnigent…");
  assert.equal(h.calls.loadURL.length, 1);
  const attempt = h.calls.loading.at(-1).attempt;
  finishLoad();
  await pending;
  assert.deepEqual(h.calls.loading.at(-1), { action: "hide", attempt });
});

it("dismisses native loading feedback when the server document fails", async (t) => {
  const h = loadNavigationHarness({
    loadServer: async () => {
      throw new Error("connection lost");
    },
  });
  t.after(h.cleanup);
  let stops = 0;
  h.webContents.stop = () => {
    stops++;
  };
  h.api.setServerResponseTimeoutMs(20);
  await assert.rejects(h.api.loadServerUrl(h.win, "https://example.com/"), /connection lost/);
  const shown = h.calls.loading.find((call) => call.action === "show");
  assert.equal(shown.label, "Opening Omnigent…");
  assert.deepEqual(h.calls.loading.at(-1), { action: "hide", attempt: shown.attempt });
  await wait(40);
  assert.equal(stops, 0);
  assert.deepEqual(h.calls.loadFile, []);
});

describe("server response deadline (src/main.js)", () => {
  const server = "http://127.0.0.1:6767";

  function stalledHarness(t, loadServer) {
    const h = loadNavigationHarness({ serverUrl: server, loadServer });
    t.after(h.cleanup);
    h.stops = 0;
    h.webContents.stop = () => {
      h.stops++;
    };
    h.api.setServerResponseTimeoutMs(20);
    return h;
  }

  it("gives the server 30s to respond", (t) => {
    const h = loadNavigationHarness();
    t.after(h.cleanup);
    assert.equal(h.api.serverResponseTimeoutMs(), 30_000);
  });

  it("returns to setup with a timeout when the server accepts but never responds", async (t) => {
    const events = [];
    t.mock.method(require("../src/diagnostics").diagnostics, "record", (...args) =>
      events.push(args),
    );
    const h = stalledHarness(t, () => new Promise(() => {}));
    await assert.rejects(h.api.loadServerUrl(h.win, server), { code: "ERR_TIMED_OUT" });
    await wait(0);
    assert.equal(h.stops, 1);
    assert.equal(h.calls.loadFile.length, 1);
    const params = new URLSearchParams(h.calls.loadFile[0][1].search);
    assert.deepEqual(
      [params.get("error"), params.get("url")],
      ["ERR_TIMED_OUT (-7)", `${server}/`],
    );
    const shown = h.calls.loading.find((call) => call.action === "show");
    assert.equal(shown.label, "Opening Omnigent…");
    assert.deepEqual(h.calls.loading.at(-1), { action: "hide", attempt: shown.attempt });
    const recorded = (name) =>
      events.filter(([event]) => event === name).map(([, fields]) => fields);
    assert.deepEqual(
      recorded("navigation_failed").map(({ origin, code }) => [origin, code]),
      [[server, "net_7"]],
    );
    assert.deepEqual(
      recorded("connection_result").map(({ outcome, code }) => [outcome, code]),
      [["failed", "ERR_TIMED_OUT"]],
    );
  });

  it("keeps loading a server document that responded before the deadline", async (t) => {
    let finishLoad;
    const h = stalledHarness(t, (url) => {
      h.emit("did-navigate", url, 200, "OK");
      return new Promise((resolve) => {
        finishLoad = resolve;
      });
    });
    const pending = h.api.loadServerUrl(h.win, server);
    await wait(60);
    assert.equal(h.stops, 0);
    assert.deepEqual(h.calls.loadFile, []);
    finishLoad();
    assert.equal(await pending, server);
    assert.equal(h.calls.loading.at(-1).action, "hide");
  });

  it("stops a superseded load at once without returning to setup", async (t) => {
    let stalled;
    const reachedLoad = new Promise((resolve) => {
      stalled = resolve;
    });
    const h = stalledHarness(t, () => {
      stalled();
      return new Promise(() => {});
    });
    const pending = h.api.loadServerUrl(h.win, server);
    await reachedLoad;
    // A newer attempt that has not navigated yet, e.g. still signing in.
    h.api.pinWindow(h.win, "https://other.example");
    assert.equal(h.stops, 1);
    await assert.rejects(pending, { name: "AbortError" });
    await wait(40);
    assert.equal(h.stops, 1);
    assert.deepEqual(h.calls.loadFile, []);
  });

  const setupError = (h) => new URLSearchParams(h.calls.loadFile[0][1].search).get("error");

  it("keeps a failed load's own error and setup fallback", async (t) => {
    const h = stalledHarness(t, async (url) => {
      h.emit("did-fail-load", -102, "ERR_CONNECTION_REFUSED", url, true);
      await wait(0);
      throw Object.assign(new Error("ERR_CONNECTION_REFUSED (-102)"), {
        code: "ERR_CONNECTION_REFUSED",
      });
    });
    await assert.rejects(h.api.loadServerUrl(h.win, server), { code: "ERR_CONNECTION_REFUSED" });
    await wait(40);
    assert.equal(h.stops, 0);
    assert.equal(h.calls.loadFile.length, 1);
    assert.equal(setupError(h), "ERR_CONNECTION_REFUSED (-102)");
  });

  it("leaves an HTTP error page to the setup fallback without stopping it", async (t) => {
    const h = stalledHarness(t, async (url) => {
      h.emit("did-navigate", url, 500, "Internal Server Error");
    });
    await assert.rejects(h.api.loadServerUrl(h.win, server), { name: "AbortError" });
    await wait(40);
    assert.equal(h.stops, 0);
    assert.equal(h.calls.loadFile.length, 1);
    assert.equal(setupError(h), "500 Internal Server Error");
  });
});

describe("OIDC system-browser sign-in wiring", () => {
  const server = "https://omni.example";
  const oidcManifest = {
    manifestVersion: 1,
    auth: { mode: "oidc", sessionCookie: "__Host-ap_session" },
  };
  const minted = (token) => async () => ({ token, expiresIn: 3600 });
  const settle = () =>
    new Promise((resolve) => {
      setTimeout(resolve, 5);
    });
  const setupQuery = (h) => new URLSearchParams(h.calls.loadFile.at(-1)?.[1]?.search ?? "");

  it("signs in through the system browser on Connect, then loads the app", async (t) => {
    const h = loadNavigationHarness({
      serverUrl: server,
      manifest: oidcManifest,
      oidc: { signIn: minted("browser-session") },
      acceptedSessions: new Set(["browser-session"]),
    });
    t.after(h.cleanup);
    await h.api.loadServerUrl(h.win, server, undefined, { interactive: true });
    assert.equal(h.calls.oidc.signIn, 1);
    const [cookie] = h.calls.cookiesSet;
    assert.equal(cookie.name, "__Host-ap_session");
    assert.equal(cookie.value, "browser-session");
    assert.equal(cookie.httpOnly, true);
    assert.deepEqual(h.calls.loadURL.at(-1), [server]);
    assert.equal(h.calls.focused, 1);
    assert.equal(h.api.windows.get(h.win).authKind, "oidc");
  });

  it("restores from the stored grant without opening the browser", async (t) => {
    const h = loadNavigationHarness({
      serverUrl: server,
      manifest: oidcManifest,
      oidc: { refresh: minted("renewed") },
      acceptedSessions: new Set(["renewed"]),
    });
    t.after(h.cleanup);
    await h.api.loadServerUrl(h.win, server);
    assert.equal(h.calls.oidc.refresh, 1);
    assert.equal(h.calls.oidc.signIn, 0);
    assert.deepEqual(h.calls.loadURL.at(-1), [server]);
  });

  it("returns a restore it can't renew to the connect screen, explaining why", async (t) => {
    const h = loadNavigationHarness({ serverUrl: server, manifest: oidcManifest });
    t.after(h.cleanup);
    await assert.rejects(h.api.loadServerUrl(h.win, server));
    await settle();
    assert.equal(h.calls.oidc.signIn, 0);
    assert.deepEqual(h.calls.loadURL, []);
    assert.equal(
      setupQuery(h).get("error"),
      "Sign in to omni.example to continue. Select Connect to open your browser.",
    );
    assert.equal(setupQuery(h).get("url"), server);
    assert.equal(h.api.windows.get(h.win).origin, null);
  });

  it("names an expired grant in the message", async (t) => {
    const h = loadNavigationHarness({
      serverUrl: server,
      manifest: oidcManifest,
      oidc: {
        refresh: async () =>
          Promise.reject(Object.assign(new Error("x"), { code: "expired_token" })),
      },
    });
    t.after(h.cleanup);
    await assert.rejects(h.api.loadServerUrl(h.win, server));
    await settle();
    assert.equal(
      setupQuery(h).get("error"),
      "Your sign-in to omni.example has expired. Select Connect to sign in again in your browser.",
    );
  });

  it("renews in place when the app asks to sign in again", async (t) => {
    const h = loadNavigationHarness({
      serverUrl: server,
      manifest: oidcManifest,
      oidc: { refresh: minted("renewed") },
      acceptedSessions: new Set(["renewed"]),
    });
    t.after(h.cleanup);
    await h.api.loadServerUrl(h.win, server);
    h.setUrl(`${server}/c/1`);
    h.emit("did-navigate", `${server}/c/1`, 200);
    let prevented = false;
    h.webContents.emitWith(
      "will-navigate",
      { preventDefault: () => (prevented = true) },
      `${server}/auth/login?return_to=/c/1`,
    );
    await settle();
    assert.equal(prevented, true, "the IdP must not load in the window");
    assert.equal(h.calls.oidc.refresh, 2);
    assert.deepEqual(h.calls.loadURL.at(-1), [`${server}/c/1`]);
  });

  it("signs out in place and returns to the connect screen without an error", async (t) => {
    const h = loadNavigationHarness({
      serverUrl: server,
      manifest: oidcManifest,
      oidc: { refresh: minted("renewed") },
      acceptedSessions: new Set(["renewed"]),
    });
    t.after(h.cleanup);
    await h.api.loadServerUrl(h.win, server);
    let prevented = false;
    h.webContents.emitWith(
      "will-navigate",
      { preventDefault: () => (prevented = true) },
      `${server}/auth/logout`,
    );
    await settle();
    assert.equal(prevented, true);
    assert.equal(h.calls.oidc.signOut, 1);
    assert.equal(setupQuery(h).get("url"), server);
    assert.equal(setupQuery(h).get("error"), null);
  });

  it("signs out from the server picker, as the app's own sign-out does", async (t) => {
    const h = loadNavigationHarness({
      serverUrl: server,
      manifest: oidcManifest,
      oidc: { refresh: minted("renewed") },
      acceptedSessions: new Set(["renewed"]),
    });
    t.after(h.cleanup);
    h.api.registerIpc();
    await h.api.loadServerUrl(h.win, server);
    h.setUrl(server);
    const pageEvent = { sender: h.webContents, senderFrame: { url: server } };
    assert.equal((await h.ipc.get("omnigent:get-server-picker")(pageEvent)).canSignOut, true);
    assert.equal(await h.ipc.get("omnigent:sign-out-of-server")(pageEvent), true);
    await settle();
    assert.equal(h.calls.oidc.signOut, 1);
    assert.equal(setupQuery(h).get("url"), server);
    assert.equal(setupQuery(h).get("error"), null);
  });

  it("still reports an incomplete sign-out when clearing the session cookie fails", async (t) => {
    const h = loadNavigationHarness({
      serverUrl: server,
      manifest: oidcManifest,
      oidc: { refresh: minted("renewed") },
      acceptedSessions: new Set(["renewed"]),
    });
    t.after(h.cleanup);
    await h.api.loadServerUrl(h.win, server);
    h.electron.session.defaultSession.cookies.remove = async () => {
      throw new Error("cookie store unavailable");
    };
    assert.equal(await h.api.signOutOfServer(h.win), false);
    await settle();
    assert.equal(setupQuery(h).get("url"), server);
    assert.match(setupQuery(h).get("error"), /^Couldn't finish signing out of /);
  });

  it("enables Sign Out only once the browser sign-in finished", async (t) => {
    let finishSignIn;
    const h = loadNavigationHarness({
      serverUrl: server,
      manifest: oidcManifest,
      oidc: {
        signIn: () =>
          new Promise((resolve) => {
            finishSignIn = () => resolve({ token: "browser-session", expiresIn: 3600 });
          }),
      },
      acceptedSessions: new Set(["browser-session"]),
    });
    t.after(h.cleanup);
    h.electron.BrowserWindow.getFocusedWindow = () => h.win;
    h.api.buildMenu();
    const item = h.calls.appMenu.getMenuItemById("sign_out_server");
    const connecting = h.api.loadServerUrl(h.win, server, undefined, { interactive: true });
    await settle();
    assert.equal(typeof finishSignIn, "function", "browser sign-in never started");
    assert.equal(item.enabled, false, "enabled while the browser sign-in is still pending");
    finishSignIn();
    await connecting;
    assert.equal(item.enabled, true);
  });

  it("offers no Sign out for a server whose sign-in isn't the shell's", async (t) => {
    const h = loadNavigationHarness({ serverUrl: server, manifest: { manifestVersion: 1 } });
    t.after(h.cleanup);
    h.api.registerIpc();
    await h.api.loadServerUrl(h.win, server);
    h.setUrl(server);
    const pageEvent = { sender: h.webContents, senderFrame: { url: server } };
    assert.equal((await h.ipc.get("omnigent:get-server-picker")(pageEvent)).canSignOut, false);
    assert.equal(await h.ipc.get("omnigent:sign-out-of-server")(pageEvent), false);
    assert.equal(h.api.windows.get(h.win).origin, server);
  });

  it("leaves accounts mode and servers without an auth block signing in in the window", async (t) => {
    // Each case builds its own harness; they run serially to keep stubs apart.
    /* oxlint-disable no-await-in-loop */
    for (const manifest of [
      { manifestVersion: 1, auth: { mode: "accounts", sessionCookie: "ap_session" } },
      { manifestVersion: 1 },
      {},
    ]) {
      const h = loadNavigationHarness({ serverUrl: server, manifest });
      t.after(h.cleanup);
      await h.api.loadServerUrl(h.win, server, undefined, { interactive: true });
      assert.equal(h.calls.oidc.refresh + h.calls.oidc.signIn, 0);
      assert.deepEqual(h.calls.loadURL.at(-1), [server]);
      assert.equal(h.api.windows.get(h.win).authKind, null);
    }
    /* oxlint-enable no-await-in-loop */
  });

  it("remembers the server's OIDC setup and uses it when the manifest can't be read", async (t) => {
    const first = loadNavigationHarness({
      serverUrl: server,
      manifest: oidcManifest,
      oidc: { refresh: minted("renewed") },
      acceptedSessions: new Set(["renewed"]),
    });
    t.after(first.cleanup);
    await first.api.loadServerUrl(first.win, server);
    const saved = JSON.parse(fs.readFileSync(first.settingsPath, "utf8"));
    assert.deepEqual(saved.oidc_servers, { [server]: "__Host-ap_session" });

    // A manifest fetch that failed (the pre-manifest baseline) must not fall
    // back to loading the IdP in the window.
    const later = loadNavigationHarness({
      serverUrl: server,
      manifest: {},
      oidc: { refresh: minted("renewed") },
      acceptedSessions: new Set(["renewed"]),
    });
    t.after(later.cleanup);
    fs.writeFileSync(later.settingsPath, JSON.stringify(saved));
    await later.api.loadServerUrl(later.win, server);
    assert.equal(later.calls.oidc.refresh, 1);
    assert.equal(later.api.windows.get(later.win).authKind, "oidc");
  });

  it("forgets the OIDC setup when the server's manifest says it signs in another way", async (t) => {
    const h = loadNavigationHarness({
      serverUrl: server,
      manifest: { manifestVersion: 1, auth: { mode: "accounts", sessionCookie: "ap_session" } },
    });
    t.after(h.cleanup);
    fs.writeFileSync(
      h.settingsPath,
      JSON.stringify({ oidc_servers: { [server]: "__Host-ap_session" } }),
    );
    await h.api.loadServerUrl(h.win, server);
    assert.equal(h.calls.oidc.refresh, 0);
    assert.deepEqual(JSON.parse(fs.readFileSync(h.settingsPath, "utf8")).oidc_servers, {});
  });

  it("keeps Databricks detection URL-based, ignoring any manifest", async (t) => {
    /* oxlint-disable no-await-in-loop */
    for (const [url, mode] of [
      ["https://ws.cloud.databricks.com/omnigent", "browser"],
      ["https://app-123.aws.databricksapps.com", "browser"],
      ["https://ws.cloud.databricks.com/omnigent", "embedded"],
    ]) {
      const h = loadNavigationHarness({
        serverUrl: url,
        manifest: oidcManifest,
        databricksMode: mode,
      });
      t.after(h.cleanup);
      await h.api.loadServerUrl(h.win, url, undefined, { interactive: true });
      assert.equal(h.calls.oidc.refresh + h.calls.oidc.signIn, 0, url);
      assert.equal(h.api.windows.get(h.win).authKind, null, url);
    }
    /* oxlint-enable no-await-in-loop */
  });
});

describe("find bar teardown (src/main.js)", () => {
  function openBar() {
    const h = loadNavigationHarness();
    const stops = [];
    h.webContents.isDestroyed = () => false;
    h.webContents.stopFindInPage = (action) => stops.push(action);
    h.win.removeListener = () => {};
    h.api.openFindBar(h.win);
    return { h, stops, bar: h.findBars[0] };
  }

  it("clears the search and refocuses the parent when the bar closes", (t) => {
    const { h, stops, bar } = openBar();
    t.after(h.cleanup);
    bar.close();
    assert.deepEqual(stops, ["clearSelection"]);
    assert.equal(h.calls.focused, 1);
  });

  it("skips the parent's webContents once Cmd+W has destroyed them", (t) => {
    const { h, bar } = openBar();
    t.after(h.cleanup);
    h.webContents.isDestroyed = () => true;
    h.webContents.stopFindInPage = () => {
      throw new TypeError("Object has been destroyed");
    };
    assert.doesNotThrow(() => bar.close());
    assert.equal(h.calls.focused, undefined);
  });

  it("tells the page the bar opened, since the menu sends no page keydown", (t) => {
    const { h } = openBar();
    t.after(h.cleanup);
    const opened = h.calls.progress.filter(({ channel }) => channel === "omnigent:find-opened");
    assert.equal(opened.length, 1);
  });

  it("closes when the window switches conversation, not within one or in a subframe, under a mount", (t) => {
    const h = loadNavigationHarness({ serverUrl: "https://omni.example/tenant/c/foo/c/alpha" });
    t.after(h.cleanup);
    h.webContents.isDestroyed = () => false;
    h.webContents.stopFindInPage = () => {};
    h.win.removeListener = () => {};
    h.api.openFindBar(h.win);
    const bar = h.findBars[0];
    h.webContents.emit(
      "did-navigate-in-page",
      "https://omni.example/tenant/c/foo/c/alpha?message=m1",
      true,
    );
    h.webContents.emit("did-navigate-in-page", "https://embed.example/#tab", false);
    assert.equal(bar.isDestroyed(), false);
    h.webContents.emit("did-navigate-in-page", "https://omni.example/tenant/c/foo/c/beta", true);
    assert.equal(bar.isDestroyed(), true);
  });
});

describe("find bar selection prefill (src/main.js)", () => {
  function harness(t, selection) {
    const h = loadNavigationHarness();
    t.after(h.cleanup);
    h.webContents.isDestroyed = () => false;
    h.webContents.stopFindInPage = () => {};
    h.win.removeListener = () => {};
    h.win.getContentBounds = () => ({ x: 0, y: 0, width: 1280, height: 860 });
    const order = [];
    h.webContents.executeJavaScriptInIsolatedWorld = async () => {
      order.push("read-selection");
      return selection.current;
    };
    const send = h.webContents.send;
    h.webContents.send = (channel, data) => {
      order.push(channel);
      send(channel, data);
    };
    return { h, order };
  }
  const prefills = (bar) =>
    bar.webContents.sent.filter(({ channel }) => channel === "omnigent:find-prefill");
  const settle = () =>
    new Promise((resolve) => {
      setImmediate(resolve);
    });

  it("fills a new bar with the page's selection once it can receive it", async (t) => {
    const { h, order } = harness(t, { current: " migration\n" });
    h.api.openFindBar(h.win);
    assert.deepEqual(order, ["read-selection", "omnigent:find-opened"]);
    const bar = h.findBars[0];
    await settle();
    assert.deepEqual(prefills(bar), []);
    bar.emit("ready-to-show");
    await settle();
    assert.deepEqual(
      prefills(bar).map(({ data }) => data.text),
      ["migration"],
    );
  });

  it("leaves a new bar empty without a usable selection", async (t) => {
    const { h } = harness(t, { current: "" });
    h.api.openFindBar(h.win);
    const bar = h.findBars[0];
    bar.emit("ready-to-show");
    await settle();
    assert.deepEqual(prefills(bar), []);
  });

  it("replaces an open bar's query with a new page selection", async (t) => {
    const selection = { current: "migration" };
    const { h } = harness(t, selection);
    h.api.openFindBar(h.win);
    const bar = h.findBars[0];
    bar.emit("ready-to-show");
    await settle();
    selection.current = "rollback";
    h.api.openFindBar(h.win);
    await settle();
    assert.equal(h.findBars.length, 1);
    assert.deepEqual(
      prefills(bar).map(({ data }) => data.text),
      ["migration", "rollback"],
    );
  });

  it("keeps the query when Cmd/Ctrl+F is pressed inside the bar", async (t) => {
    const selection = { current: "migration" };
    const { h, order } = harness(t, selection);
    h.api.openFindBar(h.win);
    const bar = h.findBars[0];
    bar.emit("ready-to-show");
    await settle();
    // A slow page read from the chat is still pending when the user, now typing in
    // the bar, presses Cmd/Ctrl+F there.
    let finishRead;
    selection.current = new Promise((resolve) => {
      finishRead = resolve;
    });
    h.api.openFindBar(h.win);
    bar.focused = true;
    order.length = 0;
    h.api.openFindBar(h.win);
    finishRead("rollback");
    await settle();
    assert.deepEqual(order, ["omnigent:find-opened"]);
    assert.ok(bar.webContents.sent.some(({ channel }) => channel === "omnigent:find-activate"));
    assert.deepEqual(
      prefills(bar).map(({ data }) => data.text),
      ["migration"],
    );
  });

  it("fills a bar that is still loading with the latest selection", async (t) => {
    const selection = { current: "migration" };
    const { h } = harness(t, selection);
    h.api.openFindBar(h.win);
    const bar = h.findBars[0];
    selection.current = "rollback";
    h.api.openFindBar(h.win);
    await settle();
    assert.deepEqual(prefills(bar), []);
    bar.emit("ready-to-show");
    await settle();
    assert.deepEqual(
      prefills(bar).map(({ data }) => data.text),
      ["rollback"],
    );
  });

  it("applies only the latest selection when Cmd/Ctrl+F is pressed twice", async (t) => {
    const selection = { current: "migration" };
    const { h } = harness(t, selection);
    h.api.openFindBar(h.win);
    const bar = h.findBars[0];
    bar.emit("ready-to-show");
    await settle();
    let finishRead;
    selection.current = new Promise((resolve) => {
      finishRead = resolve;
    });
    h.api.openFindBar(h.win);
    // The user clicks back into the chat to select another word.
    bar.focused = false;
    selection.current = "snapshot";
    h.api.openFindBar(h.win);
    await settle();
    finishRead("rollback");
    await settle();
    assert.deepEqual(
      prefills(bar).map(({ data }) => data.text),
      ["migration", "snapshot"],
    );
  });
});

describe("server names from the manifest", () => {
  const server = "https://omni.example";
  const setupEvent = (h) => ({
    sender: h.webContents,
    senderFrame: { url: `file://${h.api.SETUP_PAGE}` },
  });
  const pageEvent = (h) => ({ sender: h.webContents, senderFrame: { url: server } });
  const saved = (h) => JSON.parse(fs.readFileSync(h.settingsPath, "utf8"));
  const plain = (value) => JSON.parse(JSON.stringify(value));

  it("remembers the name after connecting and shares it with the setup page and picker", async (t) => {
    const h = loadNavigationHarness({
      serverUrl: server,
      manifest: { manifestVersion: 1, serverName: "Acme Eng" },
    });
    t.after(h.cleanup);
    h.api.registerIpc();
    await h.ipc.get("omnigent:set-server-url")(setupEvent(h), server);
    assert.deepEqual(saved(h).server_names, { [server]: "Acme Eng" });
    assert.deepEqual(plain(await h.ipc.get("omnigent:get-server-names")(setupEvent(h))), {
      [server]: "Acme Eng",
    });
    h.setUrl(server);
    const picker = plain(await h.ipc.get("omnigent:get-server-picker")(pageEvent(h)));
    assert.deepEqual(picker.serverNames, { [server]: "Acme Eng" });
  });

  it("clears a name the server no longer gives", async (t) => {
    const h = loadNavigationHarness({
      serverUrl: server,
      manifest: { manifestVersion: 1, serverName: null },
    });
    t.after(h.cleanup);
    fs.writeFileSync(h.settingsPath, JSON.stringify({ server_names: { [server]: "Old" } }));
    await h.api.loadServerUrl(h.win, server);
    assert.deepEqual(saved(h).server_names, {});
  });

  it("drops the name with its recent", async (t) => {
    const h = loadNavigationHarness({ serverUrl: server });
    t.after(h.cleanup);
    h.api.registerIpc();
    fs.writeFileSync(
      h.settingsPath,
      JSON.stringify({
        recent_servers: [`${server}/`, "https://b.example/"],
        server_names: { [server]: "Acme Eng", "https://b.example": "B" },
      }),
    );
    await h.ipc.get("omnigent:forget-recent-server")(setupEvent(h), `${server}/`);
    assert.deepEqual(saved(h).server_names, { "https://b.example": "B" });
  });

  it("names the server in the connect-screen message, the organization's name first", async (t) => {
    const oidcManifest = {
      manifestVersion: 1,
      auth: { mode: "oidc", sessionCookie: "__Host-ap_session" },
      serverName: "Acme Eng",
    };
    // A first connect that fails: the name comes from the manifest just read,
    // and nothing is saved for a server that never loaded.
    const h = loadNavigationHarness({ serverUrl: server, manifest: oidcManifest });
    t.after(h.cleanup);
    await assert.rejects(h.api.loadServerUrl(h.win, server));
    assert.equal(fs.existsSync(h.settingsPath) ? saved(h).server_names : undefined, undefined);
    await new Promise((resolve) => {
      setTimeout(resolve, 5);
    });
    const query = new URLSearchParams(h.calls.loadFile.at(-1)[1].search);
    assert.equal(
      query.get("error"),
      "Sign in to Acme Eng (omni.example) to continue. Select Connect to open your browser.",
    );

    const managed = loadNavigationHarness({
      serverUrl: server,
      manifest: oidcManifest,
      managedServers: [`${server}/`],
      managedServerNames: { [`${server}/`]: "Engineering" },
    });
    t.after(managed.cleanup);
    fs.writeFileSync(
      managed.settingsPath,
      JSON.stringify({ server_names: { [server]: "Acme Eng" } }),
    );
    await assert.rejects(managed.api.loadServerUrl(managed.win, server));
    await new Promise((resolve) => {
      setTimeout(resolve, 5);
    });
    assert.match(
      new URLSearchParams(managed.calls.loadFile.at(-1)[1].search).get("error"),
      /^Sign in to Engineering to continue/,
    );
  });

  it("keeps a saved name when the manifest couldn't be read", async (t) => {
    const h = loadNavigationHarness({ serverUrl: server, manifest: {} });
    t.after(h.cleanup);
    fs.writeFileSync(h.settingsPath, JSON.stringify({ server_names: { [server]: "Acme Eng" } }));
    await h.api.loadServerUrl(h.win, server);
    assert.deepEqual(saved(h).server_names, { [server]: "Acme Eng" });
  });

  it("prefixes multi-server notifications with the name and the host", async (t) => {
    const h = loadNavigationHarness({ serverUrl: server, notificationsSupported: true });
    t.after(h.cleanup);
    h.api.registerIpc();
    fs.writeFileSync(h.settingsPath, JSON.stringify({ server_names: { [server]: "Production" } }));
    h.api.windows.set({ isDestroyed: () => false }, { origin: "https://other.example" });
    h.setUrl(server);
    await h.ipc.get("omnigent:notify")(pageEvent(h), { title: "Done" });
    assert.equal(h.calls.notifications.at(-1).title, "[Production (omni.example)] Done");
  });

  it("drops the name of a server that falls off the recents", async (t) => {
    const h = loadNavigationHarness({ serverUrl: server });
    t.after(h.cleanup);
    h.api.registerIpc();
    const recents = [1, 2, 3, 4, 5].map((i) => `https://s${i}.example/`);
    fs.writeFileSync(
      h.settingsPath,
      JSON.stringify({
        recent_servers: recents,
        server_names: { "https://s1.example": "One", "https://s5.example": "Five" },
      }),
    );
    await h.ipc.get("omnigent:set-server-url")(setupEvent(h), server);
    assert.deepEqual(saved(h).server_names, { "https://s1.example": "One" });
  });

  it("only gives names to the setup page", async (t) => {
    const h = loadNavigationHarness({ serverUrl: server });
    t.after(h.cleanup);
    h.api.registerIpc();
    assert.throws(() => h.ipc.get("omnigent:get-server-names")(pageEvent(h)), /setup page/);
  });

  it("ignores malformed saved names", async (t) => {
    const h = loadNavigationHarness({ serverUrl: server });
    t.after(h.cleanup);
    h.api.registerIpc();
    fs.writeFileSync(
      h.settingsPath,
      JSON.stringify({
        server_names: { [server]: "Acme\u202e", "not an origin": "X", "https://b.example": 7 },
      }),
    );
    assert.deepEqual(plain(await h.ipc.get("omnigent:get-server-names")(setupEvent(h))), {
      [server]: "Acme",
    });
  });

  it("never persists names for a window that must not touch settings", async (t) => {
    const h = loadNavigationHarness({
      serverUrl: server,
      manifest: { manifestVersion: 1, serverName: "Acme Eng" },
    });
    t.after(h.cleanup);
    h.api.windows.get(h.win).ephemeral = true;
    await h.api.loadServerUrl(h.win, server);
    assert.equal(fs.existsSync(h.settingsPath) ? saved(h).server_names : undefined, undefined);
  });
});

describe("SSH connect IPC", () => {
  const server = "https://host.example/ml/omnigents";
  const fromServer = (h) => ({ sender: h.webContents, senderFrame: { url: server } });
  const fromElsewhere = (h) => ({
    sender: h.webContents,
    senderFrame: { url: "https://elsewhere.example/" },
  });
  function sshHarness(t, options = {}) {
    const h = loadNavigationHarness({ serverUrl: server, ...options });
    t.after(h.cleanup);
    h.api.registerIpc();
    return h;
  }

  it("connects only for the window's own server page and a valid destination", async (t) => {
    const h = sshHarness(t);
    const connect = h.ipc.get("omnigent:ssh-connect");

    await assert.rejects(connect(fromElsewhere(h), "devbox"), /connected server page/);
    const bad = await connect(fromServer(h), "-oProxyCommand=evil");
    assert.equal(bad.ok, false);
    assert.deepEqual(h.calls.sshConnects, []);

    assert.equal((await connect(fromServer(h), "devbox")).ok, true);
    assert.deepEqual(h.calls.sshConnects, [{ serverUrl: server, destination: "devbox" }]);
  });

  it("records the host a connect reached, for that server only", async (t) => {
    const hostId = "0123456789abcdef0123456789abcdef";
    const h = sshHarness(t, {
      sshConnectResult: { ok: true, shownInConsole: true, identity: { hostId } },
    });

    assert.equal((await h.ipc.get("omnigent:ssh-connect")(fromServer(h), "devbox")).ok, true);

    assert.equal(h.sshHosts.destination(server, hostId), "devbox");
    assert.equal(h.sshHosts.destination("https://elsewhere.example/", hostId), null);
  });

  it("records nothing for a connect that failed", async (t) => {
    const hostId = "0123456789abcdef0123456789abcdef";
    const h = sshHarness(t, { sshConnectResult: { ok: false, error: "Permission denied" } });

    await h.ipc.get("omnigent:ssh-connect")(fromServer(h), "devbox");

    assert.equal(h.sshHosts.destination(server, hostId), null);
  });

  it("records nothing for a connect that reached no host identity", async (t) => {
    const hostId = "0123456789abcdef0123456789abcdef";
    const h = sshHarness(t, { sshConnectResult: { ok: true, shownInConsole: true } });

    await h.ipc.get("omnigent:ssh-connect")(fromServer(h), "devbox");

    assert.equal(h.sshHosts.destination(server, hostId), null);
  });

  it("refuses on Windows before opening anything", async (t) => {
    const h = sshHarness(t, { platform: "win32" });

    const result = await h.ipc.get("omnigent:ssh-connect")(fromServer(h), "devbox");

    // main.js runs in its own realm, so compare plain data.
    assert.deepEqual(JSON.parse(JSON.stringify(result)), {
      ok: false,
      error: "Connecting over SSH isn't available on Windows yet.",
    });
    assert.deepEqual(h.calls.sshConnects, []);
  });

  // Run on Arca replaces SSH connect where it is offered: the managed features flag on a managed server.
  const managed = "https://workspace.cloud.databricks.com/omnigent";
  const arcaCases = {
    "a laptop with managed features on a managed server, which offers Run on Arca": [
      managed,
      true,
      false,
    ],
    "any other laptop on a Databricks server": [managed, false, true],
    "a laptop with managed features on a self-hosted server": [server, true, true],
  };
  for (const [label, [serverUrl, internalFeatures, connects]] of Object.entries(arcaCases)) {
    it(`${connects ? "connects" : "refuses"} for ${label}`, async (t) => {
      const h = sshHarness(t, { serverUrl, internalFeatures });
      const event = { sender: h.webContents, senderFrame: { url: serverUrl } };

      const result = await h.ipc.get("omnigent:ssh-connect")(event, "devbox");

      assert.equal(result.ok, connects);
      assert.equal(h.calls.sshConnects.length, connects ? 1 : 0);
      if (!connects) assert.match(result.error, /Use Run on Arca instead/);
    });
  }

  // On the remote machine, localhost is that machine; a LAN address may be reachable.
  const reachCases = {
    "a server on localhost": ["http://localhost:5190", false],
    "a server on 127.0.0.1": ["http://127.0.0.1:6767", false],
    "a server on [::1]": ["http://[::1]:6767", false],
    "a server on another machine in the network": ["http://192.168.1.20:6767", true],
  };
  for (const [label, [serverUrl, connects]] of Object.entries(reachCases)) {
    it(`${connects ? "connects" : "refuses before connecting"} for ${label}`, async (t) => {
      const h = sshHarness(t, { serverUrl });
      const event = { sender: h.webContents, senderFrame: { url: serverUrl } };

      const result = await h.ipc.get("omnigent:ssh-connect")(event, "devbox");

      assert.equal(result.ok, connects);
      assert.equal(h.calls.sshConnects.length, connects ? 1 : 0);
      if (!connects) {
        assert.equal(
          result.error,
          `devbox can't reach a server on this computer (${new URL(serverUrl).host}). Connect this window to a server devbox can reach, or, if devbox runs this server itself, run "omnigent host" there.`,
        );
      }
    });
  }

  it("gives no page a way to list the user's SSH hosts", (t) => {
    // Aliases can name internal machines, and the server page is untrusted.
    const h = sshHarness(t);

    assert.deepEqual(
      [...h.ipc.keys()].filter((channel) => /ssh/i.test(channel)),
      ["omnigent:ssh-connect"],
    );
  });
});

describe("the SSH file access question", () => {
  const server = "https://host.example/ml/omnigents";
  // SSH would start here; failing it keeps the tests off the network.
  const forwards = (tried = []) => ({
    localSocket: async (destination) => {
      tried.push(destination);
      throw new Error("no SSH in tests");
    },
  });
  const read = (h, hostId = "0123456789abcdef0123456789abcdef") =>
    h.ipc.get("omnigent:workspace-socket-request")(
      { sender: h.webContents, senderFrame: { url: server } },
      {
        hostId,
        sshTarget: "devbox_alpha.ssh",
        socketPath: "/tmp/omnigent-workspace-abc/workspace.sock",
        path: "/omnigent.api.workspace.v1alpha1.WorkspaceService/ReadFile",
        headers: {},
        body: new Uint8Array(),
      },
    );
  const savedSettings = (h) =>
    fs.existsSync(h.settingsPath) ? JSON.parse(fs.readFileSync(h.settingsPath)) : {};

  for (const [label, leave] of [
    ["closed", (h) => (h.win.isDestroyed = () => true)],
    ["moved to another server", (h) => h.api.setWindowServerUrl(h.win, "https://other.example/")],
  ]) {
    it(`saves nothing when Allow comes after its window ${label}`, async (t) => {
      const h = loadNavigationHarness({ serverUrl: server, workspaceSshForwards: forwards() });
      t.after(h.cleanup);
      h.api.registerIpc();
      const consent = Promise.withResolvers();
      let asked = 0;
      h.electron.dialog.showMessageBox = () => {
        asked++;
        return consent.promise;
      };
      const pending = read(h);
      await until(() => asked === 1, "the question");
      leave(h);
      consent.resolve({ response: 1 });

      await assert.rejects(pending, /not allowed/);
      assert.equal(savedSettings(h).ssh_file_access_servers, undefined);
    });
  }

  it("saves Allow for the server, asks none of its later hosts, and asks again once it is removed", async (t) => {
    const tried = [];
    const h = loadNavigationHarness({ serverUrl: server, workspaceSshForwards: forwards(tried) });
    t.after(h.cleanup);
    fs.writeFileSync(
      h.settingsPath,
      JSON.stringify({ ssh_file_access_servers: ["https://other.example/"] }),
    );
    h.api.registerIpc();
    const questions = [];
    let answer = 1;
    h.electron.dialog.showMessageBox = async (_win, options) => {
      questions.push([options.message, options.detail.split("\n")[0]]);
      return { response: answer };
    };

    await assert.rejects(read(h, "a".repeat(32)));
    assert.deepEqual(questions, [
      ["Read session files over SSH for host.example?", `Server: ${server}`],
    ]);
    assert.deepEqual(savedSettings(h).ssh_file_access_servers, ["https://other.example/", server]);

    await assert.rejects(read(h, "b".repeat(32)));
    assert.equal(questions.length, 1, "the saved Allow covers the server's next host");
    assert.deepEqual(tried, ["devbox_alpha.ssh", "devbox_alpha.ssh"], "each host is still probed");

    fs.writeFileSync(h.settingsPath, JSON.stringify({ ssh_file_access_servers: [] }));
    answer = 0;
    await assert.rejects(read(h, "c".repeat(32)), /not allowed/);
    assert.equal(questions.length, 2, "removing the server asks again, with no restart");
    assert.equal(tried.length, 2, "and no SSH runs after Not now");
  });
});

describe("localhost previews for hosts reached over SSH", () => {
  const server = "https://host.example/ml/omnigents";
  const hostId = "0123456789abcdef0123456789abcdef";
  const preview = "http://127.0.0.1:8787/";

  /** A window on `server` whose SSH connect reaches `hostId`, answering previews with `answer()`. */
  function previewHarness(t, answer) {
    const h = loadNavigationHarness({
      serverUrl: server,
      sshConnectResult: { ok: true, shownInConsole: true, identity: { hostId } },
    });
    t.after(h.cleanup);
    h.api.registerIpc();
    h.api.createBrowserRegistryForWindow(h.win);
    const questions = [];
    h.electron.dialog.showMessageBox = async (win, options) => {
      assert.equal(win, h.win);
      questions.push(options.message);
      return { response: answer() };
    };
    const event = { sender: h.webContents, senderFrame: { url: server } };
    const deps = h.browserIpcDeps();
    return {
      h,
      event,
      deps,
      questions,
      context: () =>
        deps.getAgentContextForEvent(event, {
          sourceHostId: hostId,
          sessionHostProtocol: 1,
          sshPreviewProtocol: 1,
        }),
      eligible: h.browserRegistryDeps().allowsLocalhost,
      connect: () => h.ipc.get("omnigent:ssh-connect")(event, "devbox"),
    };
  }

  it("asks once about a host connected over SSH, then lets its sessions open localhost pages", async (t) => {
    const { h, event, deps, questions, context, eligible, connect } = previewHarness(t, () => 1);
    const request = (url, source = hostId, from = event) =>
      deps.requestPreviewHostForEvent(from, url, {
        sourceHostId: source,
        sessionHostProtocol: 1,
        sshPreviewProtocol: 1,
      });
    const elsewhere = { sender: h.webContents, senderFrame: { url: "https://elsewhere.example/" } };

    assert.equal(await request(preview), false, "nothing is recorded for the host yet");
    assert.equal((await connect()).ok, true);
    assert.equal(eligible(context()), false);
    assert.equal(await request("https://example.com/"), false);
    assert.equal(await request(preview, "b".repeat(32)), false);
    assert.equal(await request(preview, hostId, elsewhere), false);
    assert.deepEqual(questions, []);

    assert.equal(await request(preview), true);
    assert.deepEqual(questions, ['Let sessions on "devbox" open localhost pages?']);
    assert.equal(eligible(context()), true);
    assert.equal(context().hostIsSshPreview, true);
    assert.equal(context().hostIsThisMachine, false);
    assert.equal(eligible({ ...context(), sourceHostId: "b".repeat(32) }), false);
    assert.equal(eligible(deps.getAgentContextForEvent(event, { sourceHostId: hostId })), false);
    assert.equal(
      eligible(
        deps.getAgentContextForEvent(event, { sourceHostId: hostId, sessionHostProtocol: 1 }),
      ),
      false,
      "an older renderer cannot reuse another renderer's SSH preview grant",
    );
    assert.equal(await request(preview), false, "an allowed host needs no retry");
    assert.equal(questions.length, 1);
  });

  it("keeps a verified preview destination separate from SSH file access", async (t) => {
    const proofs = [];
    let questions = 0;
    const h = loadNavigationHarness({
      serverUrl: server,
      sshPreviewVerification: async (...args) => {
        proofs.push(args);
        return true;
      },
    });
    t.after(h.cleanup);
    h.api.registerIpc();
    h.api.createBrowserRegistryForWindow(h.win);
    const approve = async () => {
      questions++;
      return { response: 1 };
    };
    h.electron.dialog.showMessageBox = approve;
    const event = { sender: h.webContents, senderFrame: { url: server } };
    const deps = h.browserIpcDeps();
    const opts = {
      sourceHostId: hostId,
      sourceSshTarget: "devbox",
      sessionHostProtocol: 1,
      sshPreviewProtocol: 1,
    };
    assert.equal(await deps.requestPreviewHostForEvent(event, preview, opts), true);
    assert.deepEqual(proofs, [[server, hostId, "devbox"]]);
    assert.equal(h.sshHosts.destination(server, hostId), null);
    const savedProof = require("../src/sshHosts").createSshHostStore(() =>
      path.join(path.dirname(h.settingsPath), "ssh-preview-hosts.json"),
    );
    assert.equal(savedProof.destination(server, hostId), "devbox");
    const context = deps.getAgentContextForEvent(event, opts);
    assert.equal(h.browserRegistryDeps().allowsLocalhost(context), true);
    h.sshHosts.record(server, hostId, "devbox");
    assert.equal(h.browserRegistryDeps().allowsLocalhost(context), true);
    h.sshHosts.record(server, hostId, "replacement");
    h.sshHosts.record(server, hostId, "devbox");
    assert.equal(h.browserRegistryDeps().allowsLocalhost(context), false);

    const consent = Promise.withResolvers();
    h.electron.dialog.showMessageBox = () => {
      questions++;
      return consent.promise;
    };
    const pending = deps.requestPreviewHostForEvent(event, preview, opts);
    await until(() => questions === 2, "fresh consent for the restored destination");
    h.sshHosts.record(server, hostId, "replacement");
    h.sshHosts.record(server, hostId, "devbox");
    consent.resolve({ response: 1 });
    assert.equal(await pending, false, "intermediate writes must invalidate pending consent too");
    assert.equal(h.browserRegistryDeps().allowsLocalhost(context), false);

    h.electron.dialog.showMessageBox = approve;
    assert.equal(await deps.requestPreviewHostForEvent(event, preview, opts), true);
    assert.equal(questions, 3);
    assert.equal(proofs.length, 1, "the file-access route is already proven");
    h.sshHosts.record(server, hostId, "replacement");
    assert.equal(h.browserRegistryDeps().allowsLocalhost(context), false);
  });

  for (const prefixed of [false, true]) {
    it(`keeps a declined host blocked until restart (prefixed: ${prefixed})`, async (t) => {
      const sourceHostId = prefixed ? `host_${hostId}` : hostId;
      const { event, deps, questions, context, eligible, connect } = previewHarness(t, () => 0);
      assert.equal((await connect()).ok, true);
      assert.equal(deps.getAgentNavigationHintForEvent(event, preview, sourceHostId), null);

      const opts = {
        sourceHostId,
        sourceSshTarget: "devbox",
        sessionHostProtocol: 1,
        sshPreviewProtocol: 1,
      };
      assert.equal(await deps.requestPreviewHostForEvent(event, preview, opts), false);
      assert.equal(await deps.requestPreviewHostForEvent(event, preview, opts), false);
      assert.equal(
        await deps.requestTrustedRemoteHostForEvent(event, preview, {
          ...opts,
          trustedRemotePreviewProtocol: 1,
        }),
        false,
      );
      assert.equal(questions.length, 1);
      assert.equal(eligible(context()), false);
      assert.match(
        deps.getAgentNavigationHintForEvent(event, preview, sourceHostId),
        prefixed ? /this host were declined/ : /"devbox" were declined/,
      );
      assert.equal(
        deps.getAgentNavigationHintForEvent(event, "https://example.com/", sourceHostId),
        null,
      );
    });
  }

  it("does not ask an older renderer even for a recorded destination or supplied hint", async (t) => {
    const { event, deps, questions, eligible, connect } = previewHarness(t, () => 1);
    assert.equal((await connect()).ok, true);
    await Promise.all(
      [undefined, 0, 2].map(async (sshPreviewProtocol) => {
        const opts = {
          sourceHostId: hostId,
          sessionHostProtocol: 1,
          sshPreviewProtocol,
          sourceSshTarget: "devbox",
        };
        assert.equal(await deps.requestPreviewHostForEvent(event, preview, opts), false);
        assert.equal(eligible(deps.getAgentContextForEvent(event, opts)), false);
      }),
    );
    assert.deepEqual(questions, []);
  });
});

describe("main-owned local host eligibility", () => {
  it("denies local eligibility when the window loses its pinned origin or is destroyed", (t) => {
    const h = loadNavigationHarness({ serverUrl: "https://server.example" });
    t.after(h.cleanup);
    h.api.createBrowserRegistryForWindow(h.win);
    const eligible = h.browserRegistryDeps().allowsLocalhost;
    const context = { hostIsThisMachine: true, sourceHostId: "local" };
    assert.equal(eligible(context), true);
    assert.equal(eligible({ ...context, revoked: true }), false);
    h.api.windows.get(h.win).origin = null;
    assert.equal(eligible(context), false);
    h.api.windows.get(h.win).origin = "https://server.example";
    h.win.isDestroyed = () => true;
    assert.equal(eligible(context), false);
  });

  it("ignores page-supplied eligibility and requires enrollment plus the protocol marker", (t) => {
    let live = true;
    let now = 0;
    const serverUrl = "https://server.example";
    const h = loadNavigationHarness({
      serverUrl,
      localHostNow: () => now,
      localHostCli: {
        readLocalHostId: () => "local",
        liveDaemonRecordFor: (target) => {
          assert.equal(target, serverUrl);
          return live ? { host_id: "local" } : null;
        },
      },
    });
    t.after(h.cleanup);
    h.api.registerIpc();
    const context = (opts) =>
      h.browserIpcDeps().getAgentContextForEvent({ sender: h.webContents }, opts);
    assert.equal(
      context({ sourceHostId: "local", sessionHostProtocol: 1, hostIsThisMachine: false })
        .hostIsThisMachine,
      true,
    );
    assert.equal(
      context({ sourceHostId: "remote", sessionHostProtocol: 1, hostIsThisMachine: true })
        .hostIsThisMachine,
      false,
    );
    assert.equal(
      context({ sourceHostId: "local", hostIsThisMachine: true }).hostIsThisMachine,
      false,
    );
    assert.equal(
      context({ sourceHostId: "local", sessionHostProtocol: "1", hostIsThisMachine: true })
        .hostIsThisMachine,
      false,
    );
    live = false;
    now = 1000;
    assert.equal(
      context({ sourceHostId: "local", sessionHostProtocol: 1, hostIsThisMachine: true })
        .hostIsThisMachine,
      false,
    );
  });
});

describe("Terminal local paths host check", () => {
  it("answers changed when enrollment ends during the stat, inside the host cache window", async (t) => {
    const serverUrl = "https://server.example";
    const dropped = path.join(fs.mkdtempSync(path.join(os.tmpdir(), "omnigent-drop-")), "a.txt");
    fs.writeFileSync(dropped, "x");
    t.after(() => fs.rmSync(path.dirname(dropped), { recursive: true, force: true }));
    let enrolled = true;
    const h = loadNavigationHarness({
      serverUrl,
      // The clock never moves, so a cached answer would still be fresh at the second check.
      localHostNow: () => 0,
      localHostCli: {
        readLocalHostId: () => "local",
        liveDaemonRecordFor: () => {
          const record = enrolled ? { host_id: "local" } : null;
          // The host leaves the server right after the first check, while main stats the item.
          enrolled = false;
          return record;
        },
      },
    });
    t.after(h.cleanup);
    h.webContents.mainFrame ??= { url: `${serverUrl}/c/conv_1` };
    h.api.registerIpc();
    const ask = h.ipc.get("omnigent:terminal-local-paths");
    const event = { sender: h.webContents, senderFrame: h.webContents.mainFrame };

    const answer = await ask(event, {
      requestId: "drop-1",
      sessionHostId: "local",
      paths: [dropped],
    });

    assert.deepEqual(JSON.parse(JSON.stringify(answer)), { ok: false, refused: "changed" });
  });
});

describe("Close menu item", () => {
  const server = "https://host.example";

  it("closes a hung page's window directly, and hands Close back once it recovers", (t) => {
    const h = loadNavigationHarness({ serverUrl: server, savedServerUrl: server });
    t.after(h.cleanup);
    h.api.registerIpc();
    h.api.createWindow();
    h.setUrl(server);
    let closes = 0;
    h.win.close = () => {
      closes++;
    };
    h.electron.BrowserWindow.getFocusedWindow = () => h.win;
    const pageEvent = { sender: h.webContents, senderFrame: { url: server } };
    h.ipc.get("omnigent:set-desktop-command-state")(pageEvent, { commands: ["close"] });
    h.api.buildMenu();
    const sentCloses = () =>
      h.calls.progress.filter((message) => message.channel === "omnigent:desktop-command").length;
    const clickClose = () => h.calls.appMenu.getMenuItemById("close").click();

    h.emit("unresponsive");
    clickClose();
    assert.equal(closes, 1);
    assert.equal(sentCloses(), 0);

    h.emit("responsive");
    clickClose();
    assert.equal(sentCloses(), 1);
    assert.equal(closes, 1);
  });

  it("rebuilds the menu for a change it shows, not for pick-list focus", (t) => {
    const h = loadNavigationHarness({ serverUrl: server, savedServerUrl: server });
    t.after(h.cleanup);
    h.api.registerIpc();
    h.api.createWindow();
    h.setUrl(server);
    h.electron.BrowserWindow.getFocusedWindow = () => h.win;
    const report = (state) =>
      h.ipc.get("omnigent:set-desktop-command-state")(
        { sender: h.webContents, senderFrame: { url: server } },
        state,
      );
    report({ commands: ["close"] });
    const built = h.calls.appMenu;
    assert.ok(built);

    report({ commands: ["close"], pickListFocused: true });
    assert.equal(h.calls.appMenu, built);
    assert.equal(h.api.windows.get(h.win).desktopCommands.pickListFocused, true);

    report({ commands: ["close", "go-back"], pickListFocused: true });
    assert.notEqual(h.calls.appMenu, built);
  });

  it("names the page whose design tool's overlay holds the keys", (t) => {
    // A fresh design tools module, whose overlays are views made here.
    const Module = require("node:module");
    const load = Module["_load"];
    class WebContentsView {
      constructor({ webContents }) {
        this.webContents = webContents;
      }
      setBackgroundColor() {}
      setBounds() {}
      setVisible() {}
    }
    Module["_load"] = function (request, ...rest) {
      if (request === "electron") return { WebContentsView };
      return load.call(this, request, ...rest);
    };
    const designToolsPath = require.resolve("../src/designTools");
    Reflect.deleteProperty(require.cache, designToolsPath);
    t.after(() => {
      Module["_load"] = load;
      Reflect.deleteProperty(require.cache, designToolsPath);
    });
    const h = loadNavigationHarness({ serverUrl: server, savedServerUrl: server });
    t.after(h.cleanup);
    h.api.registerIpc();
    h.api.createWindow();
    h.setUrl(server);
    h.electron.BrowserWindow.getFocusedWindow = () => h.win;
    h.ipc.get("omnigent:set-desktop-command-state")(
      { sender: h.webContents, senderFrame: { url: server } },
      { commands: ["close"] },
    );
    h.api.buildMenu();
    const page = Object.assign(new EventEmitter(), {
      isFocused: () => false,
      isDestroyed: () => false,
      getZoomFactor: () => 1,
    });
    const entry = {
      view: Object.assign(new EventEmitter(), { webContents: page, getBounds: () => null }),
    };
    h.api.windows.get(h.win).browserRegistry = {
      activeConversationId: () => "view-1",
      get: (id) => (id === "view-1" ? entry : undefined),
      closeAll: () => {},
    };
    const tools = require("../src/designTools").sharedDesignTools();
    const owner = Object.assign(new EventEmitter(), { isDestroyed: () => false });
    const host = {
      webContents: owner,
      isDestroyed: () => false,
      contentView: { children: [entry.view], addChildView: () => {}, removeChildView: () => {} },
    };
    const { frame, session } = tools.start("view-1", entry, {}, { send: () => {}, owner });
    t.after(() => tools.stop(entry, session));
    const overlay = Object.assign(new EventEmitter(), {
      focusedNow: false,
      isFocused: () => overlay.focusedNow,
      isDestroyed: () => false,
      focus: () => (overlay.focusedNow = true),
      setWindowOpenHandler: () => {},
      getZoomFactor: () => 1,
      setZoomFactor: () => {},
    });
    tools
      .windowOpen(host, { url: "about:blank", frameName: frame })
      .createWindow({ webContents: overlay, webPreferences: {} });
    const closeNames = () => {
      h.calls.progress.length = 0;
      h.calls.appMenu.getMenuItemById("close").click();
      return h.calls.progress.find((message) => message.channel === "omnigent:desktop-command")
        ?.data.browserViewId;
    };
    assert.equal(closeNames(), "view-1");
    overlay.focusedNow = false;
    assert.equal(closeNames(), null);
  });
});

describe("New Window keeps its source's server (src/main.js)", () => {
  it("gives a window cloned on a conversation the source's server, not the conversation's URL", (t) => {
    const h = loadNavigationHarness();
    t.after(h.cleanup);
    h.api.createWindow("https://host.example/ml/omnigents");
    h.setUrl("https://host.example/ml/omnigents/c/conv_1");
    h.electron.BrowserWindow.getFocusedWindow = () => h.win;
    h.api.buildMenu();
    h.calls.appMenu.getMenuItemById("new_window").click();
    assert.equal(h.api.windows.get(h.win).serverUrl, "https://host.example/ml/omnigents");
  });

  it("opens a window cloned from a session pop-out as a normal window", async (t) => {
    const h = loadNavigationHarness();
    t.after(h.cleanup);
    h.api.createWindow("https://host.example/ml/omnigents");
    h.setUrl("https://host.example/ml/omnigents/c/conv_1?window=session&tab=files");
    h.electron.BrowserWindow.getFocusedWindow = () => h.win;
    h.api.buildMenu();
    h.calls.appMenu.getMenuItemById("new_window").click();
    await new Promise((resolve) => {
      setImmediate(resolve);
    });
    assert.equal(h.calls.loadURL.at(-1)[0], "https://host.example/ml/omnigents/c/conv_1?tab=files");
    assert.equal(h.api.windows.get(h.win).sessionWindowId, undefined);
  });
});

describe("floating panel loading", () => {
  it("shows no connection overlay over a panel, which loads out of sight", async (t) => {
    const h = loadNavigationHarness({ platform: "darwin", loadServer: async () => {} });
    t.after(h.cleanup);
    h.api.windows.get(h.win).role = "panel";
    await h.api.loadServerUrl(h.win, "https://example.com/");
    assert.equal(
      (h.calls.loading ?? []).some((call) => call.action === "show"),
      false,
    );
  });
});

describe("session windows (src/main.js)", () => {
  const serverUrl = "https://host.example/omnigent";
  const flush = () =>
    new Promise((resolve) => {
      setImmediate(resolve);
    });

  function openSessionWindow(h, sessionId, frameUrl = h.webContents.getURL()) {
    h.api.registerIpc();
    const event = { sender: h.webContents, senderFrame: { url: frameUrl } };
    return h.ipc.get("omnigent:open-session-window")(event, sessionId);
  }

  it("opens the session in a new window on the sender's server", async (t) => {
    const h = loadNavigationHarness({ serverUrl });
    t.after(h.cleanup);
    assert.equal(openSessionWindow(h, "conv_1"), true);
    await flush();
    const { width, height, minWidth } = h.calls.windowOptions.at(-1);
    assert.deepEqual({ width, height, minWidth }, { width: 960, height: 820, minWidth: 480 });
    assert.equal(h.calls.loadURL.at(-1)[0], `${serverUrl}/c/conv_1?window=session`);
    const state = h.api.windows.get(h.win);
    assert.equal(state.serverUrl, serverUrl);
    assert.equal(state.sessionWindowId, "conv_1");
    assert.equal(state.role, "main");
  });

  it("keeps the main window's saved bounds when a session window moves or closes", async (t) => {
    const h = loadNavigationHarness({ serverUrl });
    t.after(h.cleanup);
    const saved = { x: 10, y: 20, width: 1400, height: 900, maximized: false };
    fs.writeFileSync(h.settingsPath, JSON.stringify({ window_bounds: saved }));
    openSessionWindow(h, "conv_1");
    await flush();
    assert.equal(h.calls.windowOptions.at(-1).x, undefined);
    for (const eventName of ["move", "resize", "close"]) h.emitWindow(eventName);
    assert.deepEqual(JSON.parse(fs.readFileSync(h.settingsPath, "utf8")).window_bounds, saved);
  });

  it("brings an open window for the session forward instead of opening another", (t) => {
    const h = loadNavigationHarness({ serverUrl });
    t.after(h.cleanup);
    h.api.windows.get(h.win).sessionWindowId = "conv_1";
    h.setUrl(`${serverUrl}/c/conv_1?window=session`);
    const before = h.calls.windowOptions?.length ?? 0;
    const focusedBefore = h.calls.focused ?? 0;
    assert.equal(openSessionWindow(h, "conv_1"), true);
    assert.equal(h.calls.windowOptions?.length ?? 0, before);
    assert.equal(h.calls.focused, focusedBefore + 1);
  });

  it("focuses a pop-out that is still loading instead of opening a duplicate", (t) => {
    const h = loadNavigationHarness({ serverUrl });
    t.after(h.cleanup);
    const popOut = {
      focused: 0,
      isDestroyed: () => false,
      isMinimized: () => false,
      show: () => {},
      focus: () => (popOut.focused += 1),
      webContents: { getURL: () => "" },
    };
    h.api.windows.set(popOut, { serverUrl, role: "main", sessionWindowId: "conv_1" });
    assert.equal(openSessionWindow(h, "conv_1"), true);
    assert.equal(openSessionWindow(h, "conv_1"), true);
    assert.equal(h.calls.windowOptions, undefined);
    assert.equal(popOut.focused, 2);
  });

  it("refuses untrusted pages and malformed session ids", (t) => {
    const h = loadNavigationHarness({ serverUrl });
    t.after(h.cleanup);
    assert.equal(openSessionWindow(h, "conv_1", "https://evil.example"), false);
    assert.equal(openSessionWindow(h, "../settings"), false);
    assert.equal(openSessionWindow(h, { id: "conv_1" }), false);
    assert.equal(h.calls.windowOptions, undefined);
  });
});

describe("settings-based remote previews", () => {
  for (const redirected of [false, true]) {
    it(`requires matching provenance and rereads settings (redirected: ${redirected})`, async (t) => {
      const server = "https://server.example.com/preview";
      const host = "sandbox-host";
      const h = loadNavigationHarness({ serverUrl: server });
      t.after(h.cleanup);
      h.api.registerIpc();
      h.api.createBrowserRegistryForWindow(h.win);
      const deps = h.browserIpcDeps();
      const event = { sender: h.webContents, senderFrame: { url: server } };
      const opts = { sourceHostId: host, sessionHostProtocol: 1, trustedRemotePreviewProtocol: 1 };
      const pickedServer = redirected ? "https://account.example.com/preview" : server;
      await h.api.loadServerUrl(h.win, pickedServer);
      h.api.setWindowServerUrl(h.win, server);
      h.api.pinWindow(h.win, new URL(server).origin);
      await h.win.loadURL(server);
      const context = (options = opts) => deps.getAgentContextForEvent(event, options);
      const allowed = h.browserRegistryDeps().allowsLocalhost;
      const save = (serverUrl, hostId) =>
        fs.writeFileSync(
          h.settingsPath,
          JSON.stringify({
            trusted_remote_hosts: [{ server_url: serverUrl, host_id: hostId }],
          }),
        );
      assert.equal(allowed(context()), false);
      const hint = deps.getAgentNavigationHintForEvent(
        event,
        "http://localhost:5173",
        host,
        undefined,
        false,
        true,
        1,
      );
      const advertised = JSON.parse(hint.match(/add (\{.*\}) to trusted_remote_hosts/)[1]);
      assert.deepEqual(advertised, { server_url: server, host_id: host });
      save(advertised.server_url, advertised.host_id);
      assert.equal(context().serverTarget, server);
      assert.equal(context().hostIsTrustedRemotePreview, true);
      assert.equal(context().hostIsThisMachine, false);
      assert.equal(allowed(context()), true);
      for (const trustedRemotePreviewProtocol of [undefined, 0, 2]) {
        assert.equal(allowed(context({ ...opts, trustedRemotePreviewProtocol })), false);
      }
      assert.equal(allowed(context({ ...opts, sourceHostId: "another-host" })), false);
      const loaded = context();
      h.api.setWindowServerUrl(h.win, "https://other.example.com");
      assert.equal(allowed(loaded), false);
      h.api.setWindowServerUrl(h.win, server);
      assert.equal(allowed(loaded), true);
      save("https://other.example.com", host);
      assert.equal(allowed(loaded), false);
      save(server, "another-host");
      assert.equal(allowed(loaded), false);
      fs.writeFileSync(h.settingsPath, "{}");
      assert.equal(allowed(loaded), false);
      assert.equal(context().hostIsTrustedRemotePreview, undefined);
    });
  }

  it("offers an exact settings entry only for a denied localhost permission", (t) => {
    const server = "https://server.example.com";
    const h = loadNavigationHarness({ serverUrl: server });
    t.after(h.cleanup);
    h.api.registerIpc();
    const event = { sender: h.webContents, senderFrame: { url: server } };
    const hint = (url, blocked, options = { trustedRemotePreviewProtocol: 1 }) =>
      h
        .browserIpcDeps()
        .getAgentNavigationHintForEvent(
          event,
          url,
          'host"quoted',
          undefined,
          false,
          blocked,
          options.trustedRemotePreviewProtocol,
        );
    assert.match(hint("http://localhost:5173", true), /trusted_remote_hosts/);
    assert.ok(
      hint("http://localhost:5173", true).includes(
        JSON.stringify({
          server_url: `${server}/`,
          host_id: 'host"quoted',
        }),
      ),
    );
    assert.equal(hint("http://localhost:5173", false), null);
    assert.equal(hint("https://example.com", true), null);
    assert.match(hint("http://localhost:5173", true, {}), /web app.*Update it/);
    assert.doesNotMatch(hint("http://localhost:5173", true, {}), /trusted_remote_hosts/);
  });

  it("confirms Settings grants and scopes host management to the connected server", async (t) => {
    const server = "https://server.example.com";
    const h = loadNavigationHarness({ serverUrl: server });
    t.after(h.cleanup);
    h.api.registerIpc();
    const event = { sender: h.webContents, senderFrame: { url: server } };
    const list = h.ipc.get("omnigent:get-trusted-remote-hosts");
    const add = h.ipc.get("omnigent:add-trusted-remote-host");
    const remove = h.ipc.get("omnigent:remove-trusted-remote-host");
    // IPC results cross a vm boundary, so compare plain JSON copies.
    const plain = (value) => JSON.parse(JSON.stringify(value));
    const other = { server_url: "https://other.example.com/", host_id: "other-host" };
    fs.writeFileSync(h.settingsPath, JSON.stringify({ trusted_remote_hosts: [other] }));
    let prompts = 0;
    h.electron.dialog.showMessageBox = async (_win, options) => {
      prompts++;
      assert.match(options.detail, /Server: https:\/\/server.example.com\//);
      assert.match(options.detail, /Host ID: abc123/);
      assert.equal(JSON.parse(fs.readFileSync(h.settingsPath)).trusted_remote_hosts.length, 1);
      return { response: 1 };
    };
    assert.deepEqual(plain(await list(event)), { ok: true, serverUrl: `${server}/`, hosts: [] });
    assert.equal((await add(event, other.server_url, "abc123")).ok, false);
    assert.equal((await remove(event, other.server_url, other.host_id)).ok, false);
    const unpinned = { ...event, senderFrame: { url: "https://unconnected.example.com" } };
    assert.equal((await list(unpinned)).ok, false);
    assert.equal((await add(unpinned, server, "abc123")).ok, false);
    assert.equal(prompts, 0);
    const added = plain(await add(event, `${server}/`, "ABC123"));
    assert.equal(added.ok, true);
    assert.deepEqual(added.hosts, [{ server_url: `${server}/`, host_id: "abc123" }]);
    assert.deepEqual(plain((await list(event)).hosts), added.hosts);
    assert.equal((await add(event, server, "abc123")).ok, true);
    assert.equal(prompts, 1, "existing trust is idempotent");
    assert.equal((await add(event, "not a url", "abc123")).ok, false);
    const removed = plain(await remove(event, server, "ABC123"));
    assert.equal(removed.removed, true);
    assert.deepEqual(removed.hosts, []);
    assert.equal((await remove(event, server, "abc123")).ok, false);
    assert.deepEqual(JSON.parse(fs.readFileSync(h.settingsPath)).trusted_remote_hosts, [other]);
  });

  for (const [name, contents] of [
    ["malformed", "{"],
    ["non-object", "null"],
    ["array", "[]"],
    ["unreadable", null],
  ]) {
    it(`refuses to manage trust when desktop settings are ${name}`, async (t) => {
      const server = "https://server.example.com";
      const h = loadNavigationHarness({ serverUrl: server });
      t.after(h.cleanup);
      h.api.registerIpc();
      h.api.createBrowserRegistryForWindow(h.win);
      const event = { sender: h.webContents, senderFrame: { url: server } };
      if (contents === null) fs.mkdirSync(h.settingsPath);
      else fs.writeFileSync(h.settingsPath, contents);
      h.electron.dialog.showMessageBox = () =>
        assert.fail("unreadable settings must not offer a grant");
      const list = await h.ipc.get("omnigent:get-trusted-remote-hosts")(event);
      assert.equal(list.ok, false);
      assert.match(list.error, /Could not read desktop settings/);
      assert.equal(
        (await h.ipc.get("omnigent:add-trusted-remote-host")(event, server, "example-host")).ok,
        false,
      );
      assert.equal(
        (await h.ipc.get("omnigent:remove-trusted-remote-host")(event, server, "example-host")).ok,
        false,
      );
      assert.equal(
        await h.browserIpcDeps().requestTrustedRemoteHostForEvent(event, "http://localhost:5173", {
          sourceHostId: "example-host",
          sessionHostProtocol: 1,
          trustedRemotePreviewProtocol: 1,
        }),
        false,
      );
      if (contents === null) assert.equal(fs.statSync(h.settingsPath).isDirectory(), true);
      else assert.equal(fs.readFileSync(h.settingsPath, "utf8"), contents);
    });
  }

  for (const changed of ["server", "page", "closed", "declined", "settings"]) {
    it(`does not save a Settings grant when consent is ${changed}`, async (t) => {
      const server = "https://server.example.com/app";
      const h = loadNavigationHarness({ serverUrl: server });
      t.after(h.cleanup);
      h.api.registerIpc();
      const event = { sender: h.webContents, senderFrame: { url: server } };
      const consent = Promise.withResolvers();
      let prompted = false;
      h.electron.dialog.showMessageBox = async () => {
        prompted = true;
        return consent.promise;
      };
      const pending = h.ipc.get("omnigent:add-trusted-remote-host")(event, server, "example-host");
      await until(() => prompted, "native trust confirmation");
      assert.equal(fs.existsSync(h.settingsPath), false);
      if (changed === "server") h.api.windows.get(h.win).serverUrl = `${server}/other`;
      if (changed === "page") h.setUrl("https://other.example.com");
      if (changed === "closed") h.win.isDestroyed = () => true;
      if (changed === "settings") fs.writeFileSync(h.settingsPath, "{");
      consent.resolve({ response: changed === "declined" ? 0 : 1 });
      assert.equal((await pending).ok, false);
      if (changed === "settings") assert.equal(fs.readFileSync(h.settingsPath, "utf8"), "{");
      else assert.equal(fs.existsSync(h.settingsPath), false);
    });
  }

  it("trusts a host from the native dialog and holds a decline until restart", async (t) => {
    const server = "https://server.example.com";
    const host = "sandbox-host";
    const h = loadNavigationHarness({ serverUrl: server });
    t.after(h.cleanup);
    h.api.registerIpc();
    h.api.createBrowserRegistryForWindow(h.win);
    const deps = h.browserIpcDeps();
    const event = { sender: h.webContents, senderFrame: { url: server } };
    const opts = {
      sourceHostId: host.toUpperCase(),
      sessionHostProtocol: 1,
      trustedRemotePreviewProtocol: 1,
    };
    let prompts = 0;
    h.electron.dialog.showMessageBox = async (_win, options) => {
      prompts += 1;
      assert.match(options.message, /Let sessions on/);
      assert.match(options.detail, /Host ID: (sandbox-host|other-host)/);
      return { response: prompts === 1 ? 1 : 0 };
    };
    assert.equal(
      await deps.requestTrustedRemoteHostForEvent(event, "http://localhost:5173", opts),
      true,
    );
    assert.equal(prompts, 1);
    assert.equal(deps.getAgentContextForEvent(event, opts).hostIsTrustedRemotePreview, true);
    assert.equal(
      h.browserRegistryDeps().allowsLocalhost(deps.getAgentContextForEvent(event, opts)),
      true,
    );
    // A second host is asked once, declined, and not asked again this run.
    const other = { ...opts, sourceHostId: "other-host" };
    assert.equal(
      await deps.requestTrustedRemoteHostForEvent(event, "http://localhost:5173", other),
      false,
    );
    assert.equal(
      await deps.requestTrustedRemoteHostForEvent(event, "http://localhost:5173", other),
      false,
    );
    assert.equal(prompts, 2);
    const settingsRetry = await h.ipc.get("omnigent:add-trusted-remote-host")(
      event,
      server,
      "other-host",
    );
    assert.equal(settingsRetry.ok, false);
    assert.match(settingsRetry.error, /restart Omnigent/);
    assert.equal(prompts, 2, "Settings IPC must not bypass a native decline");
    assert.match(
      deps.getAgentNavigationHintForEvent(
        event,
        "http://localhost:5173",
        "other-host",
        undefined,
        false,
        true,
        1,
      ),
      /restart Omnigent/,
    );
  });
});

describe("desktop notifications", () => {
  const server = "https://omni.example";
  const pageEvent = (h) => ({ sender: h.webContents, senderFrame: { url: server } });
  const collectGarbage = () => {
    v8.setFlagsFromString("--expose-gc");
    vm.runInNewContext("gc")();
  };

  it("opens the notification's session when it is clicked after garbage collection", async (t) => {
    const h = loadNavigationHarness({ serverUrl: server, notificationsSupported: true });
    t.after(h.cleanup);
    h.api.registerIpc();
    h.webContents.isDestroyed = () => false;
    await h.ipc.get("omnigent:notify")(pageEvent(h), {
      title: "Done",
      navigatePath: "/c/conv_abc",
    });
    // A toast can report `close` and still be clicked later from Notification Center.
    h.calls.shownNotifications.at(-1).deref().emit("close");
    await wait();
    collectGarbage();
    await wait();
    collectGarbage();

    const notification = h.calls.shownNotifications.at(-1).deref();
    assert.ok(notification, "the shown notification was garbage-collected before its click");
    notification.emit("click");
    assert.deepEqual(h.calls.progress.at(-1), {
      channel: "omnigent:notification-activated",
      data: "/c/conv_abc",
    });
  });

  it("releases clicked or failed notifications and keeps only the newest others", (t) => {
    const h = loadNavigationHarness({ serverUrl: server, notificationsSupported: true });
    t.after(h.cleanup);
    h.api.registerIpc();
    h.webContents.isDestroyed = () => false;
    const max = h.api.maxRetainedNotifications();
    for (let i = 0; i <= max; i++) {
      h.ipc.get("omnigent:notify")(pageEvent(h), { title: "Done", navigatePath: `/c/${i}` });
    }
    const shown = h.calls.shownNotifications.map((ref) => ref.deref());
    const retainedIndexes = () =>
      [...h.api.retainedNotifications()].map((notification) => shown.indexOf(notification));
    const newestIndexes = shown.map((_, index) => index).slice(1);
    assert.deepEqual(retainedIndexes(), newestIndexes);

    shown.at(-1).emit("click");
    shown.at(-3).emit("failed");
    assert.deepEqual(
      retainedIndexes(),
      newestIndexes.filter((index) => index !== max && index !== max - 2),
    );
  });
});
