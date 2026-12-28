"use strict";

// An in-process stand-in for a Mac Chrome's DevTools endpoint, for the Mac Chrome
// agent tests: browser targets, attached page sessions, navigation with its
// Page/Network events, Fetch pauses, child frames and WebSockets. It speaks
// CDP JSON through a transport (`{ send, close, onMessage, onClose }`) that
// macChromeCdp.js's CdpConnection drives as it would a real pipe.

// What a paused target still answers: Chrome handles these in the browser, not the renderer.
const answeredWhilePaused = (method) => method.startsWith("Fetch.") || method.startsWith("Target.");
const RUN = "Runtime.runIfWaitingForDebugger";
// A paused worker of these kinds answers nothing after the first command it can't, its run included.
const STALLING_TYPES = new Set(["service_worker", "shared_worker"]);

class FakeCdpBrowser {
  constructor({ ipFor = () => "93.184.215.14", titleFor = (url) => `Title of ${url}` } = {}) {
    this.ipFor = ipFor;
    this.titleFor = titleFor;
    this.targets = new Map();
    this.sessions = new Map();
    this.sent = [];
    this.messageListeners = [];
    this.closeListeners = [];
    this.nextTarget = 1;
    this.nextSession = 1;
    this.nextLoader = 1;
    this.discover = false;
    this.paused = new Map();
    this.evaluate = (expression) => ({
      result: { type: "string", value: `evaluated ${expression.length}` },
    });
    this.failChildCommand = null;
    // Browser-level commands that fail once each, as a Chrome busy starting up might.
    this.failOnce = new Set();
    // Service worker versions Chrome's ServiceWorker domain reports; `stuck` ones never stop.
    // As Chrome does, it lists them after ServiceWorker.enable's reply (null: never).
    this.serviceWorkers = [];
    this.serviceWorkerSnapshotDelayMs = 5;
    this.closed = false;
    // Browser-level auto-attach: new pages start paused, attached on a session of their own.
    this.autoAttach = null;
    // Requests a page sent while nothing held it (no Fetch on any of its sessions).
    this.unguardedRequests = [];
    this.fetchSessions = new Set();
    this.addPage("about:blank");
  }

  transport() {
    return {
      send: (text) => {
        if (this.closed) throw new Error("closed");
        queueMicrotask(() => this.handle(JSON.parse(text)));
      },
      close: () => this.close("closed"),
      onMessage: (listener) => this.messageListeners.push(listener),
      onClose: (listener) => this.closeListeners.push(listener),
    };
  }

  close(reason = "Chrome exited") {
    if (this.closed) return;
    this.closed = true;
    for (const listener of this.closeListeners) listener(reason);
  }

  emit(message) {
    if (this.closed) return;
    const text = JSON.stringify(message);
    for (const listener of this.messageListeners) listener(text);
  }

  /** A page an existing tab (`openerId`) opens, e.g. a target=_blank link, headed for `url`. */
  openPopup(openerId, url = "about:blank") {
    const page = this.addPage("about:blank", openerId, { pendingUrl: url });
    if (!page.paused) void this.startPending(page);
    return page;
  }

  // A resumed page sends its first request: held when a session of it has Fetch on.
  startPending(page) {
    const url = page.pendingUrl;
    page.pendingUrl = null;
    if (!url || url === "about:blank") return Promise.resolve();
    const held = this.pageSessions(page.targetId).some((sid) => this.fetchSessions.has(sid));
    if (!held) {
      this.unguardedRequests.push(url);
      this.navigateTo(page, url);
      return Promise.resolve();
    }
    return this.request(page.targetId, url).then((decision) => {
      if (decision.method === "Fetch.continueRequest") this.navigateTo(page, url);
    });
  }

  addPage(url, openerId, { pendingUrl = null } = {}) {
    const targetId = `T${String(this.nextTarget++).padStart(31, "0")}`;
    const page = {
      targetId,
      type: "page",
      url,
      title: url === "about:blank" ? "" : this.titleFor(url),
      openerId,
      pendingUrl,
      paused: false,
      queued: [],
      frameId: targetId,
      loaderId: `L${this.nextLoader++}`,
      history: [{ id: 1, url, title: "" }],
      historyIndex: 0,
    };
    this.targets.set(targetId, page);
    if (this.discover)
      this.emit({ method: "Target.targetCreated", params: { targetInfo: this.info(page) } });
    if (this.autoAttach) {
      const sid = `A${this.nextSession++}`;
      this.sessions.set(sid, { targetId, auto: true });
      page.paused = this.autoAttach.waitForDebuggerOnStart === true;
      this.emit({
        method: "Target.attachedToTarget",
        params: { sessionId: sid, targetInfo: this.info(page), waitingForDebugger: page.paused },
      });
    }
    return page;
  }

  info(page) {
    return {
      targetId: page.targetId,
      type: page.type,
      url: page.url,
      title: page.title,
      openerId: page.openerId,
    };
  }

  pageSessions(targetId) {
    return [...this.sessions.entries()]
      .filter(([, s]) => s.targetId === targetId && !s.child)
      .map(([id]) => id);
  }

  emitToPage(targetId, method, params) {
    for (const sessionId of this.pageSessions(targetId)) this.emit({ method, params, sessionId });
  }

  reply(id, result, sessionId) {
    this.emit({ id, result, ...(sessionId ? { sessionId } : {}) });
  }

  error(id, message, sessionId) {
    this.emit({ id, error: { code: -32000, message }, ...(sessionId ? { sessionId } : {}) });
  }

  /** Commands sent to a session, or to the browser with no session. */
  commands(sessionId) {
    return this.sent.filter((m) => m.sessionId === sessionId);
  }

  navigateTo(page, url, { remoteIPAddress = this.ipFor(url) } = {}) {
    page.url = url;
    page.title = this.titleFor(url);
    page.loaderId = `L${this.nextLoader++}`;
    page.history = page.history.slice(0, page.historyIndex + 1);
    page.history.push({ id: page.history.length + 1, url, title: page.title });
    page.historyIndex = page.history.length - 1;
    if (this.discover)
      this.emit({ method: "Target.targetInfoChanged", params: { targetInfo: this.info(page) } });
    this.emitLoad(page, remoteIPAddress);
  }

  emitLoad(page, remoteIPAddress) {
    const frame = { id: page.frameId, loaderId: page.loaderId, url: page.url };
    this.emitToPage(page.targetId, "Page.frameStartedLoading", { frameId: page.frameId });
    if (!page.url.startsWith("about:")) {
      this.emitToPage(page.targetId, "Network.responseReceived", {
        type: "Document",
        frameId: page.frameId,
        loaderId: page.loaderId,
        response: { url: page.url, remoteIPAddress },
      });
    }
    this.emitToPage(page.targetId, "Page.frameNavigated", { frame });
    // `hangLoads`: a load that commits and never finishes.
    if (!this.hangLoads) {
      this.emitToPage(page.targetId, "Page.frameStoppedLoading", { frameId: page.frameId });
    }
  }

  /** A request the page makes; resolves with the watch's decision. */
  request(targetId, url, { sessionId } = {}) {
    const requestId = `R${this.paused.size + 1}-${Math.random().toString(36).slice(2, 6)}`;
    const decided = new Promise((resolve) => {
      this.paused.set(requestId, resolve);
    });
    const params = { requestId, request: { url }, resourceType: "Image" };
    if (sessionId) this.emit({ method: "Fetch.requestPaused", params, sessionId });
    else this.emitToPage(targetId, "Fetch.requestPaused", params);
    return decided;
  }

  /** A child frame or worker auto-attached to the page, paused until resumed. */
  attachChild(targetId, childSessionId, type = "iframe") {
    this.sessions.set(childSessionId, {
      targetId,
      child: true,
      type,
      resumed: false,
      stalled: false,
      waiting: [],
    });
    this.emitToPage(targetId, "Target.attachedToTarget", {
      sessionId: childSessionId,
      targetInfo: { targetId: `${childSessionId}-target`, type },
      waitingForDebugger: true,
    });
  }

  detachChild(targetId, childSessionId) {
    this.sessions.delete(childSessionId);
    this.emitToPage(targetId, "Target.detachedFromTarget", { sessionId: childSessionId });
  }

  webSocket(targetId, url) {
    this.emitToPage(targetId, "Network.webSocketCreated", { requestId: "WS1", url });
  }

  /**
   * Hold the next `method` Chrome is sent (whose params `match`, if given) until the returned
   * release is called.
   */
  holdNext(method, match = () => true) {
    let release;
    const released = new Promise((resolve) => {
      release = resolve;
    });
    this.held ??= new Map();
    this.held.set(method, { released, match });
    return release;
  }

  handle(message) {
    const held = this.held?.get(message.method);
    if (held && held.match(message.params ?? {})) {
      this.held.delete(message.method);
      void held.released.then(() => this.handle(message));
      return undefined;
    }
    this.sent.push(message);
    const { id, method, params = {}, sessionId } = message;
    if (sessionId) return this.handleSession(id, method, params, sessionId);
    if (this.failOnce.delete(method)) return this.error(id, `${method} failed`);
    switch (method) {
      case "Browser.getVersion":
        return this.reply(id, { product: "HeadlessChrome/999" });
      case "Target.setDiscoverTargets":
        this.discover = Boolean(params.discover);
        return this.reply(id, {});
      case "Target.getTargets":
        return this.reply(id, { targetInfos: [...this.targets.values()].map((p) => this.info(p)) });
      case "Target.createTarget": {
        const page = this.addPage(params.url ?? "about:blank");
        return this.reply(id, { targetId: page.targetId });
      }
      case "Target.closeTarget": {
        const page = this.targets.get(params.targetId);
        if (!page) return this.error(id, "No target with given id found");
        this.targets.delete(params.targetId);
        for (const sid of this.pageSessions(params.targetId)) {
          this.sessions.delete(sid);
          this.emit({ method: "Target.detachedFromTarget", params: { sessionId: sid } });
        }
        if (this.discover)
          this.emit({ method: "Target.targetDestroyed", params: { targetId: params.targetId } });
        return this.reply(id, { success: true });
      }
      case "Target.attachToTarget": {
        if (!this.targets.has(params.targetId))
          return this.error(id, "No target with given id found");
        const sid = `S${this.nextSession++}`;
        this.sessions.set(sid, { targetId: params.targetId });
        // As Chrome does, every flattened attach is announced to the browser before its reply.
        this.emit({
          method: "Target.attachedToTarget",
          params: {
            sessionId: sid,
            targetInfo: this.info(this.targets.get(params.targetId)),
            waitingForDebugger: false,
          },
        });
        return this.reply(id, { sessionId: sid });
      }
      case "Target.detachFromTarget":
        this.sessions.delete(params.sessionId);
        this.fetchSessions.delete(params.sessionId);
        return this.reply(id, {});
      case "Target.setAutoAttach":
        this.autoAttach = params.autoAttach ? params : null;
        return this.reply(id, {});
      case "Browser.close":
        this.reply(id, {});
        return this.close("Browser.close");
      default:
        return this.reply(id, {});
    }
  }

  decide(id, method, params, sessionId) {
    const decide = this.paused.get(params.requestId);
    this.paused.delete(params.requestId);
    decide?.({ method, sessionId, ...params });
    return this.reply(id, {}, sessionId);
  }

  handleSession(id, method, params, sessionId) {
    const session = this.sessions.get(sessionId);
    if (!session) return this.error(id, "Session with given id not found", sessionId);
    const page = this.targets.get(session.targetId);
    if (session.child) {
      if (this.failChildCommand === method) return this.error(id, `${method} refused`, sessionId);
      // Chrome has no Fetch domain on a dedicated worker.
      if (method === "Fetch.enable" && session.type === "worker") {
        return this.error(id, "'Fetch.enable' wasn't found", sessionId);
      }
      if (!session.resumed) {
        if (method === RUN && !session.stalled) {
          session.resumed = true;
          this.reply(id, {}, sessionId);
          for (const queued of session.waiting.splice(0)) {
            this.handleSession(queued.id, queued.method, queued.params ?? {}, queued.sessionId);
          }
          return undefined;
        }
        if (session.stalled || !answeredWhilePaused(method)) {
          if (STALLING_TYPES.has(session.type)) session.stalled = true;
          session.waiting.push({ id, method, params, sessionId });
          return undefined;
        }
      }
      if (method === "Fetch.continueRequest" || method === "Fetch.failRequest") {
        return this.decide(id, method, params, sessionId);
      }
      return this.reply(id, {}, sessionId);
    }
    if (method === "Fetch.enable") this.fetchSessions.add(sessionId);
    if (method === RUN && page.paused) {
      page.paused = false;
      this.reply(id, {}, sessionId);
      for (const queued of page.queued.splice(0)) {
        this.handleSession(queued.id, queued.method, queued.params ?? {}, queued.sessionId);
      }
      return this.startPending(page);
    }
    // A paused page's renderer runs nothing, so it answers its commands once it runs.
    if (page.paused && !answeredWhilePaused(method) && method !== RUN) {
      page.queued.push({ id, method, params, sessionId });
      return undefined;
    }
    switch (method) {
      case "Page.getFrameTree":
        return this.reply(
          id,
          { frameTree: { frame: { id: page.frameId, loaderId: page.loaderId, url: page.url } } },
          sessionId,
        );
      case "Page.navigate":
        // A navigation Chrome refuses, as it reports an aborted one.
        if (this.failNavigationTo === params.url) {
          return this.reply(
            id,
            { frameId: page.frameId, errorText: "net::ERR_ABORTED" },
            sessionId,
          );
        }
        this.reply(id, { frameId: page.frameId, loaderId: `L${this.nextLoader}` }, sessionId);
        // A Chrome that dies mid-load never sends the new document's events.
        if (this.hangNavigation) return undefined;
        return this.navigateTo(page, params.url);
      case "Page.reload":
        this.reply(id, {}, sessionId);
        // `ignoreHistory`: Chrome takes the command and the page stays as it was.
        if (this.ignoreHistory) return undefined;
        page.loaderId = `L${this.nextLoader++}`;
        return this.emitLoad(page, this.ipFor(page.url));
      case "Page.getNavigationHistory":
        return this.reply(
          id,
          { currentIndex: page.historyIndex, entries: page.history },
          sessionId,
        );
      case "Page.navigateToHistoryEntry": {
        const index = page.history.findIndex((entry) => entry.id === params.entryId);
        this.reply(id, {}, sessionId);
        if (this.ignoreHistory) return undefined;
        page.historyIndex = index;
        page.url = page.history[index].url;
        page.loaderId = `L${this.nextLoader++}`;
        return this.emitLoad(page, this.ipFor(page.url));
      }
      case "Page.getLayoutMetrics":
        return this.reply(
          id,
          { cssVisualViewport: { clientWidth: 1600, clientHeight: 1000, pageX: 0, pageY: 0 } },
          sessionId,
        );
      case "Page.captureScreenshot":
        return this.reply(id, { data: Buffer.from("jpeg").toString("base64") }, sessionId);
      case "Runtime.evaluate": {
        if (params.expression === "devicePixelRatio") {
          return this.reply(id, { result: { type: "number", value: this.dpr ?? 2 } }, sessionId);
        }
        if (params.expression === "document.visibilityState") {
          const value = page.hidden ? "hidden" : "visible";
          return this.reply(id, { result: { type: "string", value } }, sessionId);
        }
        if (params.expression === "document.title") {
          return this.reply(id, { result: { type: "string", value: page.title } }, sessionId);
        }
        return this.reply(id, this.evaluate(params.expression, page), sessionId);
      }
      case "Fetch.continueRequest":
      case "Fetch.failRequest":
        return this.decide(id, method, params, sessionId);
      case "ServiceWorker.enable":
        this.reply(id, {}, sessionId);
        if (this.serviceWorkerSnapshotDelayMs === null) return undefined;
        setTimeout(
          () =>
            this.emit({
              method: "ServiceWorker.workerVersionUpdated",
              params: { versions: this.serviceWorkers.map(({ stuck: _stuck, ...v }) => v) },
              sessionId,
            }),
          this.serviceWorkerSnapshotDelayMs,
        );
        return undefined;
      case "ServiceWorker.stopAllWorkers":
        for (const version of this.serviceWorkers) version.runningStatus = "stopped";
        return this.reply(id, {}, sessionId);
      case "ServiceWorker.stopWorker": {
        this.reply(id, {}, sessionId);
        const version = this.serviceWorkers.find((v) => v.versionId === params.versionId);
        if (!version || version.stuck) return undefined;
        version.runningStatus = "stopped";
        const { stuck: _stuck, ...reported } = version;
        return this.emit({
          method: "ServiceWorker.workerVersionUpdated",
          params: { versions: [reported] },
          sessionId,
        });
      }
      default:
        return this.reply(id, {}, sessionId);
    }
  }
}

/** A launcher for MacChrome that hands it a fake browser instead of spawning Chrome. */
function fakeLauncher(browsers = []) {
  return () => {
    const browser = new FakeCdpBrowser();
    browsers.push(browser);
    let exit;
    const exited = new Promise((resolve) => {
      exit = resolve;
    });
    browser.closeListeners.push(() => exit({ code: 0, signal: null }));
    return {
      pid: 4242,
      transport: browser.transport(),
      exited,
      kill: () => browser.close("killed"),
    };
  };
}

module.exports = { FakeCdpBrowser, fakeLauncher };
