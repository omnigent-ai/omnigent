/**
 * Per-conversation WebContentsView registry.
 *
 * Keyed by the agent's conversation ID or a user tab's view ID. Each entry owns
 * its bounds and navigation; tabs in one conversation share storage.
 *
 * Pure factory — no Electron imports at module scope. All deps are injected
 * so a unit test can drive create/swap/close/closeAll/cap behavior with a
 * stub `WebContentsViewCtor` without booting Electron.
 *
 * Lifecycle invariants:
 *  - `setActive` NEVER lazy-creates — it only attaches an existing entry (so a
 *    background agent's view isn't blanked by panel mounts). Creation goes only
 *    through `getOrCreate` / `openOrNavigate`, both cap-enforcing and non-throwing.
 *  - The old active entry is detached before the new one attaches. Inactive
 *    entries stay alive (JS + agent IPCs still run), just not painting; they're
 *    detached on hide and destroyed only on explicit close.
 */

const { randomUUID } = require("node:crypto");
const {
  checkAgentNavigation,
  isAgentConnectionAllowed,
  isAgentNavigationAllowed,
  isDirectOnly,
  isLocalhostSubdomain,
  isProxyAddress,
  lookupHostAddresses,
} = require("./browserUrlPolicy");
const { isDesktopOpenRequest } = require("./desktopOpenServer");
const { createLocalFileGrants, isLocalPageUrl, localFilePrompt } = require("./browserLocalFiles");
const { createAgentNavigation } = require("./agentNavigation");
const { hasHostLocalAccess, hasThisMachineFileAccess } = require("./hostIdentity");
const { agentInputInFlight } = require("./browserInput");
const {
  forwardedKeydown,
  matchesForwardedChord,
  normalizeForwardedChords,
} = require("./browserForwardedChords");

// Each view is a separate renderer process; the cap bounds memory per window.
const DEFAULT_CAP = 20;

// Chromium's built-in PDF viewer renders a PDF in subframes of this extension.
const PDF_VIEWER_ORIGIN = "chrome-extension://mhjfbmdgcfjbbpaeojofohoefgiehjai";

const LOCAL_FILE_NOT_OPEN_ERROR =
  "navigation blocked: this local file was not opened in this session's browser tabs";
const LOCAL_FILE_HOST_ERROR =
  "navigation blocked: this session's host can't show files from this computer";
// After the user declines an agent's local-file prompt, that session's agent gets no prompt for
// this long. The user's own requests are not held back.
const AGENT_PROMPT_COOLDOWN_MS = 60_000;
const AGENT_COOLDOWN_ERROR = "Local files can't be opened for the agent right now.";
const ANOTHER_LOCAL_FILE_ERROR = "Another local file is waiting for your answer.";

// Map WebSocket handshakes onto the HTTP URL rules.
function httpUrlForWebSocket(url) {
  return url.replace(/^ws(s?):/, "http$1:");
}

/**
 * Storage partition shared by one conversation's browser views. Without an
 * explicit partition, Electron places the view on
 * `session.defaultSession`, sharing one cookie/localStorage/cache store across
 * all agents and the main window (agent A's login bleeds into agent B's view).
 * Deliberately NOT `persist:`-prefixed — an in-memory partition keeps
 * agent-visited cookies off disk and leaves nothing to clean up when a
 * conversation is deleted, while Electron still reuses the same in-memory
 * session for the name within an app run (a reopened view keeps its login).
 *
 * `scope` namespaces the partition per REGISTRY (i.e. per shell window):
 * Electron sessions are app-global, but conversation ids are only unique per
 * server — two windows connected to different servers could carry the same
 * conversationId and would otherwise share a cookie jar.
 *
 * @param {string} scope Registry-unique namespace (one per shell window).
 * @param {string} viewId Conversation ID or encoded browser-tab view ID.
 * @returns {string}
 */
function agentPartition(scope, viewId) {
  let conversationId = viewId;
  // Session IDs are UUID hex strings; tab keys follow browserViewId in
  // web/src/hooks/useBrowserTabs.ts. Only storage uses the owning session ID.
  const tab = /^browser-tab:([^:]+):[^:]+$/.exec(viewId);
  if (tab) {
    try {
      conversationId = decodeURIComponent(tab[1]);
    } catch {
      // An invalid tab key keeps its own isolated partition.
    }
  }
  return `omnigent-agent-${scope}-${conversationId}`;
}

// Monotonic per-process counter: each registry (shell window) gets a distinct
// default partition scope. In-memory partitions never outlive the process, so
// no cross-run uniqueness is needed.
let registrySeq = 0;

function createBrowserViewRegistry({
  WebContentsViewCtor, // (opts) => new WebContentsView(opts) — injectable for tests
  createBoundsController, // bounds-controller factory (createBrowserViewBoundsController)
  attachToHost, // (view) => mainWindow.contentView.addChildView(view)
  detachFromHost: removeFromHost, // (view) => mainWindow.contentView.removeChildView(view)
  sendToRenderer, // (channel, payload) => mainWindow.webContents.send(...)
  getHostZoomFactor = () => 1,
  getHostDisplayScaleFactor = () => null,
  isHostFocused = () => true,
  // Give the shell window keyboard focus, for a chord forwarded from a page.
  focusHost = () => {},
  // Which keys write text depends on the OS (AltGr arrives as Ctrl+Alt off the Mac).
  platform = process.platform,
  // Desktop affordances for the pane's context menu; injected so the registry
  // stays Electron-free. No-op defaults keep tests and non-menu hosts simple.
  openUrlExternal = () => {}, // (url) => shell.openExternal(url)
  copyTextToClipboard = () => {}, // (text) => clipboard.writeText(text)
  showContextMenu = () => {}, // (items) => Menu.buildFromTemplate(items).popup(...)
  onSuppressionChange = () => {}, // dismiss shell-owned UI when an overlay hides the pane
  allowsLocalhost: contextAllowsLocalhost = () => false,
  // (hostname, partition) => Promise<string[]> for the agent DNS check, and
  // (url, partition) => Promise<string> ("DIRECT" or a PAC-style proxy list).
  resolveHost = lookupHostAddresses,
  resolveProxy = async () => "DIRECT",
  cap = DEFAULT_CAP,
  historyLoadTimeoutMs = 10_000,
  // Partition namespace for this registry's views — see agentPartition.
  // Injectable so tests can pin it; defaults to a per-instance unique value.
  partitionScope = `w${++registrySeq}`,
  // Local files the user approved, per partition (browserLocalFiles.js).
  localFiles = createLocalFileGrants(),
  // The clock for the agent prompt cooldown; injectable so tests can move it.
  now = () => Date.now(),
} = {}) {
  function detachFromHost(view) {
    // A native surface can outlive removal from the host tree.
    try {
      view.setVisible(false);
    } finally {
      removeFromHost(view);
    }
  }

  const entries = new Map(); // conversationId -> BrowserViewEntry
  const pendingNavigations = new Map();

  // A continuation consumes its original generation without superseding a newer navigation.
  function beginAgentNavigation(conversationId, retryToken) {
    if (retryToken !== undefined && pendingNavigations.get(conversationId) !== retryToken) {
      return null;
    }
    const generation = randomUUID();
    pendingNavigations.set(conversationId, generation);
    // Closes a prompt no request still wants, once this turn's requests have joined it.
    const partition = partitionOf(conversationId);
    queueMicrotask(() => releaseLocalFilePrompt(partition));
    return Object.assign(() => pendingNavigations.get(conversationId) === generation, {
      retryToken: generation,
    });
  }
  const allowsLocalhost = (context) => !context?.revoked && contextAllowsLocalhost(context);
  const partitionOf = (conversationId) => agentPartition(partitionScope, conversationId);

  // The URL rules, plus local pages: those open only under a grant in the view's partition.
  function navigationVerdict(conversationId, url, { allowLocalhost }) {
    if (isLocalPageUrl(url)) {
      return localFiles.allows(partitionOf(conversationId), url)
        ? { ok: true }
        : { ok: false, error: LOCAL_FILE_NOT_OPEN_ERROR };
    }
    return isAgentNavigationAllowed(url, { allowLocalhost });
  }

  const LOCAL_FILE_CANCELLED = Object.freeze({
    ok: false,
    cancelled: true,
    error: "Opening the local file was cancelled.",
  });

  // One confirmation per window (this registry), so a page or agent can't stack prompts.
  // Its waiters are the requests for the file, each as { isCurrent } until it has an answer.
  let pendingLocalFile = null;
  // When an agent's prompt was last declined, per partition (see AGENT_PROMPT_COOLDOWN_MS).
  const agentCooldownUntil = new Map();

  function agentCooldownActive(partition) {
    return (agentCooldownUntil.get(partition) ?? 0) > now();
  }

  const samePrompt = (prompt, partition, requested) =>
    prompt.partition === partition && prompt.requested === requested;

  function addWaiter(prompt, isCurrent) {
    const waiter = { isCurrent };
    prompt.waiters.add(waiter);
    return waiter;
  }

  // Shows the window's one prompt for a request and holds it until the user answers. The
  // dialog's signal closes it when releaseLocalFilePrompt finds that nobody still wants it.
  function askLocalFile(partition, parsed, found, confirm, requestedBy) {
    const prompt = {
      partition,
      requested: parsed.requested,
      controller: new AbortController(),
      aborted: false,
      answer: null,
      waiters: new Set(),
    };
    pendingLocalFile = prompt;
    prompt.answer = (async () => {
      let answered = null; // null when the dialog failed, which counts as no answer
      try {
        const shown = { ...localFilePrompt(parsed, found), signal: prompt.controller.signal };
        answered = (await confirm(shown)) === true;
      } catch {
        answered = null;
      } finally {
        if (pendingLocalFile === prompt) pendingLocalFile = null;
      }
      // Only the user's own decline starts the agent's cooldown, not a dialog that was closed.
      if (answered === false && !prompt.aborted && requestedBy === "agent") {
        agentCooldownUntil.set(partition, now() + AGENT_PROMPT_COOLDOWN_MS);
      }
      return answered === true && !prompt.aborted;
    })();
    return prompt;
  }

  // Closes the pending prompt once no request still wants it. Without a partition any prompt
  // counts; `force` closes it even while a request waits, as when its view is gone.
  function releaseLocalFilePrompt(partition, { force = false } = {}) {
    const prompt = pendingLocalFile;
    if (!prompt || prompt.aborted) return;
    if (partition !== undefined && prompt.partition !== partition) return;
    if (!force && [...prompt.waiters].some((waiter) => waiter.isCurrent())) return;
    prompt.aborted = true;
    pendingLocalFile = null;
    prompt.controller.abort();
  }

  /**
   * Turn a typed `file:` URL into the view's local page URL. A file no grant covers
   * opens only if `confirm` (a main-owned prompt) approves it.
   *
   * An agent's request never waits on the disk for its answer: a file that can't open still
   * gets the prompt, and every outcome that doesn't open is the same error to the caller.
   *
   * @param {string} conversationId
   * @param {string} fileUrl
   * @param {(grant: { filePath: string, root: string, scope: string, signal: AbortSignal }) =>
   *   Promise<boolean>} confirm
   * @param {{ isCurrent?: () => boolean, requestedBy?: "user" | "agent" }} [opts] whether the
   *   request still wants the file once the user answers, and who asked. An approval is kept
   *   only while some request for the file still wants it.
   * @returns {Promise<{ ok: true, url: string } | { ok: false, error: string, cancelled?: true }>}
   */
  async function openLocalFile(
    conversationId,
    fileUrl,
    confirm,
    { isCurrent = () => true, requestedBy = "user" } = {},
  ) {
    const parsed = localFiles.parseFileUrl(fileUrl);
    if (!parsed.ok) return parsed;
    const partition = partitionOf(conversationId);
    const agent = requestedBy === "agent";
    if (agent && agentCooldownActive(partition)) return { ok: false, error: AGENT_COOLDOWN_ERROR };
    // An agent joins a pending prompt for its path before any await. A retry that supersedes
    // the prompt registers in the same turn, so releaseLocalFilePrompt keeps the prompt open.
    let waiting = null; // { prompt, waiter }, removed again when this request returns
    if (agent && pendingLocalFile) {
      if (!samePrompt(pendingLocalFile, partition, parsed.requested)) {
        return { ok: false, error: ANOTHER_LOCAL_FILE_ERROR };
      }
      const prompt = pendingLocalFile;
      waiting = { prompt, waiter: addWaiter(prompt, isCurrent) };
    }
    try {
      const found = await localFiles.inspect(fileUrl);
      if (!agent && !found.ok) return found;
      // A grant already covers the file, so it opens for an agent without a prompt. That shows the
      // file exists only inside a folder the user approved.
      let grant = found.ok ? localFiles.find(partition, found.filePath) : null;
      if (!grant) {
        if (!waiting) {
          const current = pendingLocalFile;
          if (current && !samePrompt(current, partition, parsed.requested)) {
            return { ok: false, error: ANOTHER_LOCAL_FILE_ERROR };
          }
          if (!current && !isCurrent()) return LOCAL_FILE_CANCELLED;
          const prompt = current ?? askLocalFile(partition, parsed, found, confirm, requestedBy);
          waiting = { prompt, waiter: addWaiter(prompt, isCurrent) };
        }
        if (!(await waiting.prompt.answer)) return LOCAL_FILE_CANCELLED;
        // An approval is kept only while a request for the file still wants it.
        if (![...waiting.prompt.waiters].some((waiter) => waiter.isCurrent())) {
          return LOCAL_FILE_CANCELLED;
        }
        // A file that can't open is never granted.
        if (!found.ok) return found;
        grant = localFiles.find(partition, found.filePath) ?? localFiles.add(partition, found);
      }
      if (!isCurrent()) return LOCAL_FILE_CANCELLED;
      const { search, hash } = new URL(fileUrl.trim());
      return { ok: true, url: localFiles.pageUrl(grant, found.filePath, { search, hash }) };
    } finally {
      if (waiting) waiting.prompt.waiters.delete(waiting.waiter);
    }
  }

  /** The address the user sees for a view's URL: a local page's `file:` URL, else unchanged. */
  function displayUrl(conversationId, url) {
    return localFiles.displayUrl(partitionOf(conversationId), url) ?? url;
  }

  function needsAgentViewRevocation(entry, nextContext) {
    const context = entry?.agentContext;
    return (
      hasHostLocalAccess(context) &&
      (context.revoked ||
        !hasHostLocalAccess(nextContext) ||
        nextContext.sourceHostId !== context.sourceHostId)
    );
  }

  async function revokeAgentView(conversationId, isCurrent = beginAgentNavigation(conversationId)) {
    const entry = get(conversationId);
    const context = entry?.agentContext;
    if (!context) return { ok: true };
    context.revoked = true;
    try {
      await entry.view.webContents.loadURL("about:blank");
      if (!isCurrent() || get(conversationId) !== entry || entry.agentContext !== context) {
        return { ok: false, error: "navigation superseded or closed" };
      }
      entry.agentContext = null;
      entry.lastRequestedUrl = "about:blank";
      return { ok: true };
    } catch {
      return { ok: false, error: "Unable to clear the previous browser page" };
    }
  }
  let activeConversationId = null;
  // When true, the active view is hidden in place (setVisible(false)) so DOM
  // overlays (dialogs, menus, tooltips, toasts) aren't covered by the native
  // layer, which always paints above the renderer regardless of z-index. Sticky
  // across attaches: a view that becomes active while suppressed stays hidden.
  let overlaySuppressed = false;
  let recentSessionSwitchSupported = false;
  // The app chords the renderer handles itself; none until a renderer that handles them asks.
  let forwardedChords = [];
  // The list a started host navigation set aside, until a new document commits or the old one stays.
  let heldForwardedChords = null;
  // Set by an SPA that opens `browser-open-tab` requests as new tabs; an older
  // SPA would drop them, so modifier-clicks navigate in place until declared.
  let openTabSupported = false;

  // Apply the current suppress flag to the active view (no-op with none active).
  function applyActiveVisibility() {
    if (activeConversationId === null) return;
    const entry = entries.get(activeConversationId);
    if (!entry) return;
    try {
      entry.view.setVisible(!overlaySuppressed);
    } catch {
      /* view destroyed */
    }
  }

  function setSuppressed(suppressed) {
    overlaySuppressed = !!suppressed;
    applyActiveVisibility();
    onSuppressionChange(overlaySuppressed);
    return { ok: true };
  }

  function makeEntry(conversationId, view) {
    const entry = {
      conversationId,
      view,
      boundsController: createBoundsController({
        getZoomFactor: getHostZoomFactor,
        getDisplayScaleFactor: getHostDisplayScaleFactor,
        setBounds: (bounds) => {
          // Only paint the active entry; inactive views are detached (no-op).
          if (activeConversationId === conversationId) {
            try {
              view.setBounds(bounds);
            } catch {
              /* destroyed */
            }
          }
        },
      }),
      // Last URL we EXPLICITLY requested (not getURL(), which drifts as the page
      // navigates) — lets openOrNavigate skip reissuing loadURL on a re-mount.
      lastRequestedUrl: "",
      // Enables navigation guards; renderer IPC always sets it.
      navigationPolicyEnforced: false,
      agentContext: null,
      // Design-mode listeners + webContents, set by browserIpc's enable handler
      // and cleared on disable/close (console-message forwarder + native-gesture
      // tracker). Null until design mode is enabled for this entry.
      designModeListener: null,
      designModeInputListener: null,
      designModeWebContents: null,
      recentSessionSwitching: false,
    };
    return entry;
  }

  function get(conversationId) {
    return entries.get(conversationId) || null;
  }

  function getOrCreate(conversationId) {
    const existing = entries.get(conversationId);
    if (existing) return { ok: true, entry: existing, created: false };
    if (entries.size >= cap) {
      return { ok: false, error: "browser view cap reached — close one", cap };
    }
    const view = WebContentsViewCtor({
      webPreferences: {
        // Per-conversation storage isolation — see agentPartition.
        partition: agentPartition(partitionScope, conversationId),
        nodeIntegration: false,
        contextIsolation: true,
        sandbox: true,
      },
    });
    const entry = makeEntry(conversationId, view);
    entries.set(conversationId, entry);
    installWindowOpenPolicy(entry);
    attachViewContextMenu(entry);
    attachAgentNavGuard(conversationId, entry);
    attachRecentSessionInput(entry);
    return { ok: true, entry, created: true };
  }

  // Popups never open the system browser (an abuse vector for agent-visited
  // pages): background-tab clicks go to a supporting renderer as new tabs, others
  // load in this view. loadURL skips will-navigate, so enforce policy here.
  function installWindowOpenPolicy(entry) {
    const wc = entry.view && entry.view.webContents;
    if (!wc || typeof wc.setWindowOpenHandler !== "function") return;
    wc.setWindowOpenHandler(({ url, disposition }) => {
      let parsed;
      try {
        parsed = new URL(url);
      } catch {
        return { action: "deny" }; // unparseable URL — nothing safe to open
      }
      const localPage = isLocalPageUrl(url);
      if (parsed.protocol !== "http:" && parsed.protocol !== "https:" && !localPage) {
        return { action: "deny" };
      }
      if (entry.navigationPolicyEnforced || localPage) {
        const verdict = navigationVerdict(entry.conversationId, url, {
          allowLocalhost: allowsLocalhost(entry.agentContext),
        });
        if (!verdict.ok) {
          sendToRenderer("browser-nav-blocked", {
            conversationId: entry.conversationId,
            url,
            error: verdict.error,
          });
          return { action: "deny" };
        }
      }
      if (disposition === "background-tab" && openTabSupported) {
        sendToRenderer("browser-open-tab", { conversationId: entry.conversationId, url });
        return { action: "deny" };
      }
      try {
        beginAgentNavigation(entry.conversationId);
        wc.loadURL(url);
      } catch {
        /* view destroyed mid-click */
      }
      return { action: "deny" };
    });
  }

  // Right-click menu for the child view — the shell window's own menu covers
  // only the shell webContents, so without one a pane link can be neither
  // opened externally nor copied. "Open Link in Browser" is user-chosen, so
  // shell.openExternal is safe here (unlike the page-initiated path above).
  // Items are plain data; the host (main.js) builds the actual Electron Menu.
  function attachViewContextMenu(entry) {
    const wc = entry.view && entry.view.webContents;
    if (!wc || typeof wc.on !== "function") return;
    wc.on("context-menu", (_event, params) => {
      // An agent's right-click opens the page's own menu, never the shell's.
      if (entry.suppressContextMenuUntil > Date.now()) return;
      const items = [];
      if (params.linkURL) {
        if (/^https?:\/\//i.test(params.linkURL)) {
          items.push({
            label: "Open Link in Browser",
            click: () => openUrlExternal(params.linkURL),
          });
        }
        items.push({
          label: "Copy Link Address",
          click: () => copyTextToClipboard(params.linkURL),
        });
      }
      if (typeof params.selectionText === "string" && params.selectionText.trim() !== "") {
        if (items.length > 0) items.push({ type: "separator" });
        items.push({ label: "Copy", click: () => wc.copy() });
      }
      if (items.length === 0) return;
      showContextMenu(items);
    });
  }

  // Hook will-navigate/will-redirect: they can block; did-navigate fires too late.
  function attachAgentNavGuard(conversationId, entry) {
    const wc = entry.view && entry.view.webContents;
    if (!wc || typeof wc.on !== "function") return;
    const guard = (event, targetUrl) => {
      const localPage = isLocalPageUrl(targetUrl);
      if (!entry.navigationPolicyEnforced && !localPage) return;
      // The PDF viewer renders in its own extension subframes; Chromium limits who can load them.
      if (
        event?.isMainFrame === false &&
        typeof targetUrl === "string" &&
        targetUrl.startsWith(`${PDF_VIEWER_ORIGIN}/`)
      ) {
        return;
      }
      const verdict = navigationVerdict(conversationId, targetUrl, {
        allowLocalhost: allowsLocalhost(entry.agentContext),
      });
      if (!verdict.ok) {
        try {
          event.preventDefault();
        } catch {
          /* event shape without preventDefault — nothing to cancel */
        }
        sendToRenderer("browser-nav-blocked", {
          conversationId,
          url: targetUrl,
          error: verdict.error,
        });
        // Lets agent history navigation report the block.
        if (event?.isMainFrame !== false) entry.agentNavBlockedError = verdict.error;
      }
    };
    wc.on("will-navigate", (event, targetUrl) => {
      beginAgentNavigation(conversationId);
      guard(event, targetUrl);
    });
    wc.on("will-redirect", guard);
    // Subframe navigations (iframes) can also reach an internal host; guard them
    // too. Older Electron may not emit this event — harmless if it never fires.
    wc.on("will-frame-navigate", (event) => {
      // will-frame-navigate passes a single event whose `.url` is the target.
      guard(event, event && event.url);
    });
  }

  // The embedded page owns a separate WebContents, so Ctrl+Tab never reaches
  // the shell renderer's window listener. Forward only the recent-session
  // gesture; all other page keyboard input remains local to the page.
  function cancelRecentSessionInput(entry, notifyRenderer) {
    if (!entry.recentSessionSwitching) return;
    entry.recentSessionSwitching = false;
    if (notifyRenderer) {
      sendToRenderer("browser-recent-session-input", {
        type: "keydown",
        key: "Escape",
        code: "Escape",
        ctrlKey: false,
        shiftKey: false,
        altKey: false,
        metaKey: false,
        repeat: false,
      });
    }
  }

  function cancelRecentSessionSwitch() {
    if (activeConversationId === null) return { ok: true };
    const entry = entries.get(activeConversationId);
    if (entry) cancelRecentSessionInput(entry, false);
    return { ok: true };
  }

  function setRecentSessionSwitchSupported(supported) {
    recentSessionSwitchSupported = !!supported;
    if (!recentSessionSwitchSupported) {
      entries.forEach((entry) => cancelRecentSessionInput(entry, false));
    }
    return { ok: true };
  }

  function setOpenTabSupported(supported) {
    openTabSupported = !!supported;
    return { ok: true };
  }

  // During a host navigation an update waits with the held list: the old renderer that sent it
  // may stay, and a replacement document asks for its own keys.
  function setForwardedChords(chords) {
    const chordList = normalizeForwardedChords(chords);
    if (heldForwardedChords !== null) heldForwardedChords = chordList;
    else forwardedChords = chordList;
    return { ok: true, count: chordList.length };
  }

  // A navigation may replace the renderer with a bundle that never asks, so pages keep their
  // keys until it ends; a navigation that supersedes another keeps the list already held.
  function holdForwardedChords() {
    if (heldForwardedChords === null) heldForwardedChords = forwardedChords;
    forwardedChords = [];
  }

  // The navigation ended: `restore` when the old renderer stayed, so its keys work again.
  function releaseForwardedChords(restore) {
    if (heldForwardedChords === null) return;
    if (restore) forwardedChords = heldForwardedChords;
    heldForwardedChords = null;
  }

  // Hand the renderer's app chords to it, focused, so ⌘K acts as if the page weren't there.
  function forwardAppChord(event, input) {
    if (!matchesForwardedChord(forwardedChords, input, platform)) return false;
    event.preventDefault();
    focusHost();
    sendToRenderer("browser-forwarded-input", forwardedKeydown(input));
    return true;
  }

  function attachRecentSessionInput(entry) {
    // Another view taking keys for the page (the design tools' overlay) forwards them too.
    entry.forwardRecentSessionInput = (wc) => forwardRecentSessionInputFrom(entry, wc);
    forwardRecentSessionInputFrom(entry, entry.view && entry.view.webContents);
  }

  function forwardRecentSessionInputFrom(entry, wc) {
    if (!wc || typeof wc.on !== "function") return;
    wc.on("before-input-event", (event, input) => {
      // An agent's key presses are for the page, never the shell.
      if (agentInputInFlight(wc)) return;
      if (forwardAppChord(event, input)) return;
      if (!recentSessionSwitchSupported) return;
      const type =
        input && input.type === "keyDown"
          ? "keydown"
          : input && input.type === "keyUp"
            ? "keyup"
            : null;
      if (type === null) return;
      const key = input.key || "";
      const startsSwitching =
        type === "keydown" && key === "Tab" && input.control && !input.alt && !input.meta;
      const commitsSwitching =
        type === "keyup" && key === "Control" && entry.recentSessionSwitching;
      const cancelsSwitching =
        type === "keydown" && key === "Escape" && entry.recentSessionSwitching;
      if (!startsSwitching && !commitsSwitching && !cancelsSwitching) return;

      if (startsSwitching || cancelsSwitching) event.preventDefault();
      sendToRenderer("browser-recent-session-input", {
        type,
        key,
        code: input.code || key,
        ctrlKey: !!input.control,
        shiftKey: !!input.shift,
        altKey: !!input.alt,
        metaKey: !!input.meta,
        repeat: !!input.isAutoRepeat,
      });
      if (startsSwitching) entry.recentSessionSwitching = true;
      else entry.recentSessionSwitching = false;
    });
    wc.on("blur", () => {
      cancelRecentSessionInput(entry, !isHostFocused());
    });
  }

  function checkAgentNavigationWithPolicy(url, { allowLocalhost, partition }) {
    return checkAgentNavigation(url, {
      allowLocalhost,
      resolveHost: (hostname) => resolveHost(hostname, partition),
    });
  }

  // The IPC first hop uses the same partition resolver as network preflight. A grant
  // outlives the session's host, and its file resolves on this computer, so an agent's
  // local page needs a session on this machine; tunneled localhost doesn't count. The
  // user's own tabs keep their grants.
  async function checkAgentNavigationFor(
    conversationId,
    url,
    agentContext,
    { requestedBy = "agent" } = {},
  ) {
    if (isLocalPageUrl(url)) {
      if (
        requestedBy === "agent" &&
        (agentContext?.revoked || !hasThisMachineFileAccess(agentContext))
      ) {
        return { ok: false, error: LOCAL_FILE_HOST_ERROR };
      }
      return navigationVerdict(conversationId, url, { allowLocalhost: false });
    }
    return checkAgentNavigationWithPolicy(url, {
      allowLocalhost: allowsLocalhost(agentContext),
      partition: agentPartition(partitionScope, conversationId),
    });
  }

  // Agent viewport sizing and back / forward / reload.
  const agentNavigation = createAgentNavigation({
    entries,
    isActive: (conversationId) => activeConversationId === conversationId,
    checkAgentNavigationFor,
    historyLoadTimeoutMs,
    beginAgentNavigation,
    displayUrl,
  });

  function entryForWebContents(webContentsId) {
    for (const entry of entries.values()) {
      try {
        if (entry.view.webContents.id === webContentsId) return entry;
      } catch {
        continue; // destroyed
      }
    }
    return null;
  }

  function requestPolicyFor(webContentsId, partition) {
    const entry = entryForWebContents(webContentsId);
    if (entry) {
      return entry.navigationPolicyEnforced
        ? {
            allowLocalhost: allowsLocalhost(entry.agentContext),
            conversationId: entry.conversationId,
            partition: partition ?? agentPartition(partitionScope, entry.conversationId),
          }
        : null;
    }
    if (!partition) return null;
    // Workers may lack a registered view. Every partition owner must grant
    // loopback; orphaned workers and partitions with blank tabs are public-only.
    const owners = [...entries.values()].filter(
      (owner) => agentPartition(partitionScope, owner.conversationId) === partition,
    );
    return {
      allowLocalhost:
        owners.length > 0 &&
        owners.every(
          (owner) => owner.navigationPolicyEnforced && allowsLocalhost(owner.agentContext),
        ),
      partition,
    };
  }

  function hostnameOf(url) {
    return URL.canParse(url) ? new URL(url).hostname : "";
  }

  // Resolve named hosts in the owning partition before any request is sent.
  // IP literals and exact loopback names need only the URL check; `*.localhost`
  // must also be on a direct route so a proxy never receives the request.
  async function shouldCancelAgentRequest({ webContentsId, url }, partition) {
    // A page in an embedded browser pane must not steer the user's main window.
    if (isDesktopOpenRequest(url)) return true;
    const policy = requestPolicyFor(webContentsId, partition);
    if (!policy) return false;
    const policyUrl = httpUrlForWebSocket(url);
    let verdict = await checkAgentNavigationWithPolicy(policyUrl, policy);
    const hostname = hostnameOf(policyUrl);
    if (verdict.ok && isLocalhostSubdomain(hostname)) {
      verdict = await checkDirectLocalhostRoute(url, hostname, policy.partition);
    }
    if (verdict.ok) return false;
    if (policy.conversationId) {
      sendToRenderer("browser-nav-blocked", {
        conversationId: policy.conversationId,
        url,
        error: verdict.error,
      });
    }
    return true;
  }

  // Cache hits can omit the connected IP, so guarded HTTP requests bypass
  // cache reads with no-cache while preserving the page's existing directives.
  function agentRequestHeaders({ webContentsId, requestHeaders }, partition) {
    if (!requestPolicyFor(webContentsId, partition)) return {};
    const headers = {};
    const directives = new Map(); // lowercased → as sent, keeping e.g. no-store
    for (const [name, value] of Object.entries(requestHeaders ?? {})) {
      if (name.toLowerCase() !== "cache-control") {
        headers[name] = value;
        continue;
      }
      for (const directive of String(value).split(",")) {
        const trimmed = directive.trim();
        if (trimmed && !directives.has(trimmed.toLowerCase())) {
          directives.set(trimmed.toLowerCase(), trimmed);
        }
      }
    }
    if (!directives.has("no-cache")) directives.set("no-cache", "no-cache");
    return { requestHeaders: { ...headers, "Cache-Control": [...directives.values()].join(", ") } };
  }

  // Chromium pins `*.localhost` to loopback, so only a proxy could send it
  // anywhere else; an unknown route counts as proxied. WebSockets keep their
  // ws(s) URL here because Chromium picks their proxy by that scheme.
  async function checkDirectLocalhostRoute(requestUrl, hostname, partition) {
    const blocked = {
      ok: false,
      error: `navigation blocked: host "${hostname}" may be routed through a proxy`,
    };
    try {
      return isDirectOnly(await resolveProxy(requestUrl, partition)) ? { ok: true } : blocked;
    } catch {
      return blocked;
    }
  }

  async function shouldCancelAgentResponse(
    { webContentsId, url, ip, resourceType, statusCode },
    partition,
  ) {
    const policy = requestPolicyFor(webContentsId, partition);
    if (!policy) return false;
    const policyUrl = httpUrlForWebSocket(url);
    const hostname = hostnameOf(policyUrl);
    const localhostSubdomain = isLocalhostSubdomain(hostname);
    // WebSocket upgrades omit the connected IP.
    const ipLessUpgrade = !ip && resourceType === "webSocket" && statusCode === 101;
    let verdict;
    if (policy.allowLocalhost && localhostSubdomain) {
      // A loopback IP may be a local proxy's, so `*.localhost` also needs a direct route.
      verdict = ipLessUpgrade ? { ok: true } : isAgentConnectionAllowed(policyUrl, ip, policy);
      if (verdict.ok) {
        verdict = await checkDirectLocalhostRoute(url, hostname, policy.partition);
      }
    } else if (ipLessUpgrade) {
      // Repeating the DNS check cannot rule out a DNS change before the connection.
      verdict = await checkAgentNavigationWithPolicy(policyUrl, policy);
    } else {
      verdict = isAgentConnectionAllowed(policyUrl, ip, policy);
    }
    if (verdict.ok) return false;
    // Through a proxy `ip` is the proxy's address; accept it only if it is one
    // (same-IP limit documented on isProxyAddress). A proxy would resolve
    // `*.localhost` on its own network, so those must connect to loopback.
    const proxied =
      !!ip &&
      !localhostSubdomain &&
      (await isProxyAddress(ip, await resolveProxy(policyUrl, policy.partition), (proxyHost) =>
        resolveHost(proxyHost, policy.partition),
      ));
    if (proxied) return false;
    if (policy.conversationId) {
      sendToRenderer("browser-nav-blocked", {
        conversationId: policy.conversationId,
        url,
        error: verdict.error,
      });
    }
    return true;
  }

  function openOrNavigate(conversationId, url, bounds, opts) {
    const force = !!(opts && opts.force);
    if (needsAgentViewRevocation(get(conversationId), opts?.agentContext)) {
      return { ok: false, error: "Previous browser page must be cleared before navigating" };
    }
    // Validate before creating a view.
    if (opts && opts.agent && url) {
      const verdict = navigationVerdict(conversationId, url, {
        allowLocalhost: allowsLocalhost(opts.agentContext),
      });
      if (!verdict.ok) {
        return { ok: false, error: verdict.error };
      }
    }
    const result = getOrCreate(conversationId);
    if (!result.ok) return result;
    const { entry, created } = result;
    // Latch policy for this URL's redirect chain; URL-less remounts keep the prior state.
    if (url) {
      entry.navigationPolicyEnforced = !!(opts && opts.agent);
      entry.agentContext = entry.navigationPolicyEnforced ? (opts.agentContext ?? null) : null;
    }
    if (bounds) entry.boundsController.setRendererBounds(bounds);
    // Only attach immediately when this is the active conversation; otherwise
    // create-detached and let `setActive(conversationId)` attach on user switch.
    if (created && activeConversationId === conversationId) {
      applyActiveVisibility();
      try {
        attachToHost(entry.view);
      } catch {
        /* host gone */
      }
    }
    // Signal the renderer a view now exists. On a fresh conversation the view is
    // created detached (no host-active-changed fires), so without this the pane
    // never mounts its placeholder or calls setActive to attach it.
    if (created) {
      sendToRenderer("browser-view-created", { conversationId });
    }
    if (url) {
      // Reissue loadURL on a fresh entry, a different requested URL, or `force`
      // (agent "bring me back"). Comparing lastRequestedUrl — not getURL(), which
      // drifts with in-page nav — stops a re-mount from refreshing to the initial URL.
      if (created || force || entry.lastRequestedUrl !== url) {
        entry.lastRequestedUrl = url;
        try {
          entry.view.webContents.loadURL(url);
        } catch (e) {
          return { ok: false, error: `loadURL failed: ${e && e.message ? e.message : e}` };
        }
      }
    }
    return { ok: true, entry, created };
  }

  function setActive(conversationId) {
    // null = "detach everything" sentinel (no pane mounted): stop painting over
    // the React layout, but keep the view so its agent can still drive it.
    if (conversationId === null || conversationId === undefined) {
      if (activeConversationId !== null) {
        const prev = entries.get(activeConversationId);
        if (prev) {
          cancelRecentSessionInput(prev, true);
          try {
            detachFromHost(prev.view);
          } catch {
            /* view already detached */
          }
        }
        activeConversationId = null;
        sendToRenderer("browser-host-active-changed", { conversationId: null });
      }
      return { ok: true };
    }
    const next = entries.get(conversationId);
    if (!next) {
      // No view for this conversation: still detach whatever was visible, else
      // switching A (has browser) → B (none) leaves A painted over B's page.
      if (activeConversationId !== null) {
        const prev = entries.get(activeConversationId);
        if (prev) {
          cancelRecentSessionInput(prev, true);
          try {
            detachFromHost(prev.view);
          } catch {
            /* view already detached */
          }
        }
        activeConversationId = null;
        sendToRenderer("browser-host-active-changed", { conversationId: null });
      }
      return { ok: false, error: "No browser view" };
    }
    if (activeConversationId === conversationId) {
      // Already active — repositioning bounds is a re-apply, not a swap.
      next.boundsController.resync();
      return { ok: true };
    }
    if (activeConversationId !== null) {
      const prev = entries.get(activeConversationId);
      if (prev) {
        cancelRecentSessionInput(prev, true);
        try {
          detachFromHost(prev.view);
        } catch {
          /* detached / destroyed */
        }
      }
    }
    activeConversationId = conversationId;
    // Restore a retained view, or keep it hidden under a live overlay.
    applyActiveVisibility();
    try {
      attachToHost(next.view);
    } catch {
      /* host gone */
    }
    next.boundsController.resync();
    sendToRenderer("browser-host-active-changed", { conversationId });
    return { ok: true };
  }

  function close(conversationId, reason) {
    releaseLocalFilePrompt(partitionOf(conversationId), { force: true });
    pendingNavigations.delete(conversationId);
    const entry = entries.get(conversationId);
    if (!entry) return { ok: true, removed: false };
    cancelRecentSessionInput(entry, true);
    if (activeConversationId === conversationId) {
      try {
        detachFromHost(entry.view);
      } catch {
        /* view already detached */
      }
      activeConversationId = null;
    }
    // Detach any design-mode listeners before closing the webContents, so a
    // closed view leaves nothing dangling. No-op if design mode was never on.
    if (entry.designModeWebContents) {
      if (entry.designModeListener) {
        try {
          entry.designModeWebContents.removeListener("console-message", entry.designModeListener);
        } catch {
          /* destroyed */
        }
      }
      if (entry.designModeInputListener) {
        try {
          entry.designModeWebContents.removeListener("input-event", entry.designModeInputListener);
        } catch {
          /* destroyed */
        }
      }
      entry.designModeListener = null;
      entry.designModeInputListener = null;
      entry.designModeWebContents = null;
    }
    entry.boundsController.clear();
    try {
      entry.view.webContents.close();
    } catch {
      /* already destroyed */
    }
    entries.delete(conversationId);
    sendToRenderer("browser-view-closed", { conversationId, reason: reason || null });
    return { ok: true, removed: true };
  }

  function closeAll(reason) {
    releaseLocalFilePrompt(undefined, { force: true });
    pendingNavigations.clear();
    for (const conversationId of [...entries.keys()]) {
      close(conversationId, reason);
    }
  }

  return {
    // Lifecycle
    get,
    getOrCreate,
    openOrNavigate,
    beginAgentNavigation,
    needsAgentViewRevocation,
    revokeAgentView,
    checkAgentNavigation: checkAgentNavigationFor,
    openLocalFile,
    displayUrl,
    resolveLocalFileRequest: (partition, url) => localFiles.resolveRequest(partition, url),
    ...agentNavigation,
    shouldCancelAgentRequest,
    agentRequestHeaders,
    shouldCancelAgentResponse,
    setActive,
    setSuppressed,
    cancelRecentSessionSwitch,
    setRecentSessionSwitchSupported,
    setForwardedChords,
    holdForwardedChords,
    releaseForwardedChords,
    setOpenTabSupported,
    close,
    closeAll,
    // Introspection
    activeConversationId: () => activeConversationId,
    isSuppressed: () => overlaySuppressed,
    size: () => entries.size,
    has: (conversationId) => entries.has(conversationId),
    forEach: (fn) => entries.forEach(fn),
    // Constants exposed for tests / main.js wiring
    cap,
  };
}

module.exports = {
  createBrowserViewRegistry,
  agentPartition,
  DEFAULT_CAP,
};
