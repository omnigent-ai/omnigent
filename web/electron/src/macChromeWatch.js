"use strict";

// Hold a Mac Chrome tab the agent has used to the agent navigation policy, from
// the Mac's own network vantage point, by the in-app browser's rules
// (browserViewRegistry.js), whose policy functions it calls. It fails closed:
// - every request waits for the policy (browserUrlPolicy.js) before Chrome
//   sends it: never private networks, and localhost only where the session's
//   host may open it, as in the in-app browser (`setAllowLocalhost`);
// - a frame or worker it can't hold is never resumed, and while it lives the
//   page is not shown to the agent;
// - a page Chrome fetched anything for from an address the policy refuses (a
//   DNS answer that changed after the check, a redirect hop), or without an
//   address it could check, or that opened a WebSocket to such a host, is
//   withheld from the agent. The cache and service workers are bypassed so every
//   response reports where Chrome connected for it.
//
// Accepted residuals, for which it relies on Chrome's Local Network Access
// checks (a public page can't reach private or local addresses without them):
// - a WebSocket isn't interceptable, so one to a refused address is only
//   detected (its page is withheld), not prevented;
// - a DNS answer that changes between the check and the connection;
// - a new worker's or frame's responses before its Network.enable reply go
//   unjudged (a paused one answers only once running), though its requests
//   are held;
// - a worker's refusal withholds its origin's agent tabs, not a tab that only
//   embeds that origin in a frame.
// Mac Chrome never launches with those checks off: its command line never
// sets them, and macChrome.js drops any chrome://flags entry for them before
// each launch. Chrome has no DevTools query for whether a feature is on, so
// that is ensured rather than read back; an admin's Chrome policy is Chrome's.

const {
  checkAgentNavigation,
  isAgentConnectionAllowed,
  isAgentNavigationAllowed,
  isDirectOnly,
  isLocalhostSubdomain,
  isProxyAddress,
} = require("./browserUrlPolicy");
const { withTimeout } = require("./withTimeout");

const FETCH_PATTERNS = { patterns: [{ urlPattern: "*", requestStage: "Request" }] };
const AUTO_ATTACH = { autoAttach: true, waitForDebuggerOnStart: true, flatten: true };
// Fetched afresh, so each response says where Chrome connected for it (the runner does the same).
const NETWORK_PARAMS = {
  "Network.setCacheDisabled": { cacheDisabled: true },
  "Network.setBypassServiceWorker": { bypass: true },
};
const VERDICT_TTL_MS = 30 * 1000;
const MAX_VERDICTS = 256;
const MAX_DOCUMENTS = 64;
const VERDICT_TIMEOUT_MS = 5000;
// Schemes that fetch nothing from the network.
const LOCAL_SCHEMES = new Set(["about:", "data:", "blob:"]);
// A dedicated worker's requests pass through its page's Fetch, and Chrome has no Fetch domain on it.
const PAGE_FETCHED_TYPES = new Set(["worker"]);

const UNSEEN_ERROR =
  "the agent hasn't seen where this page was loaded from; reload it with browser_reload, or navigate to it, first";
const UNGUARDED_ERROR =
  "the desktop couldn't hold one of this page's frames or workers to the agent's network policy, so the page isn't shown to the agent";
const CHECKING_ERROR =
  "the page opened a connection the desktop is still checking; try again in a moment";
const WATCH_ENDED_ERROR = "the desktop stopped watching this tab; try again";

function hostnameOf(url) {
  return URL.canParse(url) ? new URL(url).hostname : "";
}

/**
 * Chromium pins `*.localhost` to loopback, so only a proxy could send it elsewhere; an
 * unknown route counts as proxied. The in-app browser's rule (browserViewRegistry.js).
 */
async function directLocalhostRoute(url, hostname, resolveProxy) {
  const blocked = {
    ok: false,
    error: `navigation blocked: host "${hostname}" may be routed through a proxy`,
  };
  try {
    return resolveProxy && isDirectOnly(await resolveProxy(url)) ? { ok: true } : blocked;
  } catch {
    return blocked;
  }
}

/**
 * The policy's verdict for a request to `url`, from the Mac's own name resolution, as the
 * in-app browser judges its agent views' requests: localhost only where the session's host
 * may use it (`allowLocalhost`).
 */
async function requestVerdict(url, { resolveHost, resolveProxy, allowLocalhost = false } = {}) {
  const protocol = protocolOf(url);
  if (LOCAL_SCHEMES.has(protocol)) return { ok: true };
  if (protocol !== "http:" && protocol !== "https:" && protocol !== "ws:" && protocol !== "wss:") {
    return { ok: false, error: `navigation blocked: ${protocol || "this"} URLs aren't allowed` };
  }
  const httpUrl = url.replace(/^ws/i, "http");
  const hostname = hostnameOf(httpUrl);
  const tooLong = `navigation blocked: checking "${hostname}" took too long`;
  const verdict = await withTimeout(
    checkAgentNavigation(httpUrl, { allowLocalhost, ...(resolveHost ? { resolveHost } : {}) }),
    VERDICT_TIMEOUT_MS,
    tooLong,
  ).catch((error) => ({ ok: false, error: error.message }));
  if (verdict.ok && isLocalhostSubdomain(hostname)) {
    return directLocalhostRoute(url, hostname, resolveProxy);
  }
  return verdict;
}

/** Answer a held request by the policy; a refusal fails it. */
async function answerPausedRequest(send, { requestId, request }, verdictFor) {
  const verdict = await verdictFor(request.url).catch((error) => ({
    ok: false,
    error: error.message,
  }));
  await (
    verdict.ok
      ? send("Fetch.continueRequest", { requestId })
      : send("Fetch.failRequest", { requestId, errorReason: "BlockedByClient" })
  ).catch(() => {});
  return verdict;
}

/**
 * Whether what came in `response` may reach the agent, by where Chrome connected for it, as
 * the in-app browser judges its agent views' responses: a response without an address is
 * refused (Chrome's own redirects, an HSTS upgrade, carry nothing and are judged by URL),
 * localhost only where allowed and `*.localhost` only on a direct route, and a proxy's own
 * address is allowed.
 */
async function responseVerdict(
  response,
  { hop = false, resolveProxy, resolveHost, allowLocalhost = false } = {},
) {
  const url = String(response?.url ?? "");
  const ip = response?.remoteIPAddress || null;
  const hostname = hostnameOf(url);
  const localhostSubdomain = isLocalhostSubdomain(hostname);
  let verdict =
    hop && !ip && isInternalRedirect(response)
      ? isAgentNavigationAllowed(url, { allowLocalhost })
      : isAgentConnectionAllowed(url, ip, { allowLocalhost });
  if (verdict.ok && allowLocalhost && localhostSubdomain) {
    verdict = await directLocalhostRoute(url, hostname, resolveProxy);
  }
  // A proxy would resolve `*.localhost` on its own network, so those must connect to loopback.
  if (!verdict.ok && ip && !localhostSubdomain && resolveProxy) {
    try {
      if (await isProxyAddress(ip, await resolveProxy(url), resolveHost)) verdict = { ok: true };
    } catch {
      /* unknown: stays refused */
    }
  }
  return verdict;
}

/**
 * Hold a service or shared worker Chrome attached at browser level to the policy for its
 * whole life, whichever tab started it, as a tab's watch holds the tab: its requests wait
 * for the policy, and its responses are judged by where Chrome connected for them. A new
 * worker runs only once its requests are held; one that can't be held stays paused.
 * Chrome doesn't hold the requests of a worker already running when the agent started, so
 * that one is refused at once. A refusal is `onRefused`, whose caller withholds the
 * worker's origin from the agent and ends the worker; the next one starts paused and is
 * held from its start. Responses before its `Network.enable` reply go unjudged, as for a
 * tab's child worker: a paused worker answers it only once running.
 */
async function guardBrowserWorker(
  connection,
  { sessionId, targetInfo = {}, waitingForDebugger = false },
  {
    resolveHost,
    resolveProxy,
    allowLocalhost = () => false,
    onRefused = () => {},
    log = () => {},
  } = {},
) {
  const send = (method, params) => connection.send(method, params, { sessionId });
  // Asked per request: whether every agent tab may open localhost now.
  const policy = () => ({ resolveHost, resolveProxy, allowLocalhost: allowLocalhost() === true });
  const kind = targetInfo.type ?? "worker";
  let refused = false;
  const refuse = (error) => {
    if (refused) return;
    refused = true;
    log(`Mac Chrome refused a ${kind}: ${error}`);
    try {
      onRefused(`a ${kind} this page uses ${error}`);
    } catch {
      /* a listener's own bug */
    }
  };
  const judge = async (response, hop) => {
    if (!/^https?:\/\//i.test(String(response?.url ?? ""))) return;
    const verdict = await responseVerdict(response, { hop, ...policy() });
    if (!verdict.ok) refuse(`got something the agent may not see: ${verdict.error}`);
  };
  const onEvent = (method, params, eventSession) => {
    if (method === "Target.detachedFromTarget" && params.sessionId === sessionId) {
      connection.removeListener("event", onEvent);
      return;
    }
    if (eventSession !== sessionId) return;
    if (method === "Fetch.requestPaused") {
      void answerPausedRequest(send, params, (url) => requestVerdict(url, policy()));
    } else if (method === "Network.responseReceived") {
      void judge(params.response, false);
    } else if (method === "Network.requestWillBeSent" && params.redirectResponse) {
      void judge(params.redirectResponse, true);
    } else if (method === "Network.webSocketCreated") {
      void requestVerdict(params.url, policy()).then((verdict) => {
        if (!verdict.ok) refuse(`opened a WebSocket the agent may not: ${verdict.error}`);
      });
    }
  };
  if (!waitingForDebugger) {
    refuse("was running before the agent's network policy could hold its requests");
    return;
  }
  connection.on("event", onEvent);
  try {
    await send("Fetch.enable", FETCH_PATTERNS);
  } catch (error) {
    log(`Mac Chrome left a ${kind} paused it couldn't hold: ${error.message}`);
    return;
  }
  try {
    await send("Runtime.runIfWaitingForDebugger");
    await send("Network.enable");
    // Fetched afresh where Chrome allows it, so its responses say where they came from.
    await send("Network.setCacheDisabled", NETWORK_PARAMS["Network.setCacheDisabled"]).catch(
      () => {},
    );
  } catch (error) {
    refuse(`couldn't be watched (${error.message})`);
  }
}

function isInternalRedirect(response) {
  const headers = response.headers ?? {};
  return (
    response.status === 307 &&
    Object.keys(headers).some((name) => name.toLowerCase() === "non-authoritative-reason")
  );
}

function protocolOf(url) {
  try {
    return new URL(url).protocol;
  } catch {
    return "";
  }
}

class MacChromeWatch {
  constructor(
    page,
    { resolveHost, resolveProxy, onBlocked = () => {}, now = Date.now, log = () => {} } = {},
  ) {
    this.page = page;
    this.onBlocked = onBlocked;
    this.resolveHost = resolveHost;
    this.resolveProxy = resolveProxy;
    this.now = now;
    this.log = log;
    // Whether the session's host may open localhost now, as the in-app browser decides it:
    // asked for every request and response, so a host no longer allowed is refused at once.
    this.allowsLocalhost = () => false;
    this.verdicts = new Map();
    this.documents = new Map();
    this.mainFrameId = null;
    this.currentLoaderId = null;
    // Child session id → its target, and the children that couldn't be held (until they go).
    this.children = new Map();
    this.unguarded = new Set();
    this.checking = 0;
    this.ended = false;
    this.onMessage = (_event, method, params, sessionId) => this.onEvent(method, params, sessionId);
  }

  /**
   * Hold the tab from now on. A `paused` one (a new pop-up, waiting for the debugger) answers
   * only Chrome's browser-side commands until it runs, so it runs once its requests are held,
   * and the rest of the watch catches up as it does; nothing it fetched before is seen.
   */
  async start({ paused = false } = {}) {
    this.page.on("message", this.onMessage);
    this.page.once("detach", () => {
      this.ended = true;
    });
    if (paused) {
      await this.page.sendCommand("Fetch.enable", FETCH_PATTERNS);
      await this.page.sendCommand("Target.setAutoAttach", AUTO_ATTACH);
      // A tab's main frame has its target's id; the documents it loads are recorded as they come.
      this.mainFrameId = this.page.targetId;
      const later = [
        "Network.enable",
        "Network.setCacheDisabled",
        "Network.setBypassServiceWorker",
        "Page.enable",
      ];
      for (const method of later) {
        this.page.sendCommand(method, NETWORK_PARAMS[method]).catch((error) => {
          // Fail closed: without them the page's responses and documents go unjudged.
          this.unguarded.add(this.page.sessionId ?? "page");
          this.log(`Mac Chrome couldn't watch an agent pop-up (${method}): ${error.message}`);
        });
      }
      await this.page.sendCommand("Runtime.runIfWaitingForDebugger");
      return;
    }
    await this.page.sendCommand("Page.enable");
    for (const method of [
      "Network.enable",
      "Network.setCacheDisabled",
      "Network.setBypassServiceWorker",
    ]) {
      // oxlint-disable-next-line no-await-in-loop -- in order, before the tab is used
      await this.page.sendCommand(method, NETWORK_PARAMS[method]);
    }
    await this.page.sendCommand("Fetch.enable", FETCH_PATTERNS);
    await this.page.sendCommand("Target.setAutoAttach", AUTO_ATTACH);
    const { frameTree } = await this.page.sendCommand("Page.getFrameTree");
    this.mainFrameId = frameTree?.frame?.id ?? null;
    this.currentLoaderId = frameTree?.frame?.loaderId ?? null;
    // Loaded before the watch began, so where it came from is unknown, unless it fetched nothing.
    const url = frameTree?.frame?.url ?? "";
    if (this.currentLoaderId) {
      const local = LOCAL_SCHEMES.has(protocolOf(url));
      this.recordDocument(this.currentLoaderId, url, local ? null : UNSEEN_ERROR, local);
    }
  }

  /**
   * Why the agent may not see the page now (`loaderId`: one of the tab's documents, the
   * current one by default), or null when it may. A document it no longer remembers is unseen.
   */
  documentError(loaderId = this.currentLoaderId) {
    if (this.ended) return WATCH_ENDED_ERROR;
    if (this.unguarded.size > 0) return UNGUARDED_ERROR;
    if (this.checking > 0) return CHECKING_ERROR;
    const document = this.documents.get(loaderId);
    if (!document) return UNSEEN_ERROR;
    if (document.error) return document.error;
    // Judging its URL now would trust today's DNS for bytes it fetched earlier.
    return document.connected ? null : UNSEEN_ERROR;
  }

  /** The URL the watch recorded for one of the tab's documents, or null. */
  documentUrl(loaderId) {
    return this.documents.get(loaderId)?.url ?? null;
  }

  /** Whether `targetId` is one of this tab's frames or workers, so a pop-up it opens is the agent's. */
  hasChildTarget(targetId) {
    for (const child of this.children.values()) if (child.targetId === targetId) return true;
    return false;
  }

  /** Follow the session's localhost rule: a function asked live, or a fixed answer. */
  setAllowLocalhost(allowsLocalhost) {
    this.allowsLocalhost =
      typeof allowsLocalhost === "function" ? allowsLocalhost : () => allowsLocalhost === true;
  }

  localhostAllowed() {
    try {
      return this.allowsLocalhost() === true;
    } catch {
      return false;
    }
  }

  policy() {
    return {
      resolveHost: this.resolveHost,
      resolveProxy: this.resolveProxy,
      allowLocalhost: this.localhostAllowed(),
    };
  }

  /** The policy's verdict for a URL, reused per origin for a while. */
  async verdictFor(url) {
    const protocol = protocolOf(url);
    if (!["http:", "https:", "ws:", "wss:"].includes(protocol)) {
      return requestVerdict(url, this.policy());
    }
    const policy = this.policy();
    // Kept per answer too: a host that may no longer open localhost gets no old verdict.
    const key = `${policy.allowLocalhost ? "localhost" : "public"}|${new URL(url.replace(/^ws/i, "http")).origin}`;
    const cached = this.verdicts.get(key);
    if (cached && this.now() - cached.at < VERDICT_TTL_MS) return cached.verdict;
    const verdict = await requestVerdict(url, policy);
    this.verdicts.delete(key);
    this.verdicts.set(key, { at: this.now(), verdict });
    if (this.verdicts.size > MAX_VERDICTS) this.verdicts.delete(this.verdicts.keys().next().value);
    return verdict;
  }

  recordDocument(loaderId, url, error, connected = false) {
    const earlier = this.documents.get(loaderId);
    this.documents.delete(loaderId);
    // A refused redirect hop stays against the document it led to.
    this.documents.set(loaderId, {
      url,
      error: earlier?.error ?? error,
      connected: Boolean(earlier?.connected || connected),
    });
    if (this.documents.size > MAX_DOCUMENTS) {
      this.documents.delete(this.documents.keys().next().value);
    }
  }

  taint(loaderId, error) {
    const target = loaderId ?? this.currentLoaderId;
    if (!target) return;
    const document = this.documents.get(target);
    if (document) document.error ??= error;
    else this.recordDocument(target, "", error);
  }

  send(method, params, sessionId) {
    return this.page.sendCommand(
      method,
      params,
      !sessionId || sessionId === this.page.sessionId ? undefined : sessionId,
    );
  }

  onEvent(method, params, sessionId) {
    if (this.ended) return;
    const own = !sessionId || sessionId === this.page.sessionId;
    switch (method) {
      case "Fetch.requestPaused":
        void this.onRequest(params, sessionId);
        return;
      case "Target.attachedToTarget":
        void this.guardChild(params);
        return;
      case "Target.detachedFromTarget":
        this.children.delete(params.sessionId);
        this.unguarded.delete(params.sessionId);
        return;
      case "Page.frameNavigated":
        // The page's own events carry "" for their session, as Electron's debugger does.
        if (!params.frame?.parentId && own) {
          this.mainFrameId = params.frame.id;
          this.currentLoaderId = params.frame.loaderId;
          // A document that needed no network (about:blank) has no response to judge.
          if (
            LOCAL_SCHEMES.has(protocolOf(params.frame.url)) &&
            !this.documents.has(params.frame.loaderId)
          ) {
            this.recordDocument(params.frame.loaderId, params.frame.url, null, true);
          }
        }
        return;
      case "Network.requestWillBeSent":
        // A redirect hop's response is judged like any other: it may have come from a refused address.
        if (params.redirectResponse) {
          void this.judgeResponse({ ...params, response: params.redirectResponse }, own, {
            hop: true,
          });
        }
        return;
      case "Network.responseReceived":
        void this.judgeResponse(params, own);
        return;
      case "Network.webSocketCreated":
        void this.onWebSocket(params);
        return;
      default:
    }
  }

  async onRequest(params, sessionId) {
    const send = (method, commandParams) => this.send(method, commandParams, sessionId);
    const verdict = await answerPausedRequest(send, params, (url) => this.verdictFor(url));
    if (verdict.ok) return;
    this.log(`Mac Chrome blocked an agent tab's request: ${verdict.error}`);
    // The user's own navigations in this tab are held too; the viewer can say why.
    try {
      this.onBlocked({
        targetId: this.page.targetId,
        url: params.request.url,
        error: verdict.error,
      });
    } catch {
      /* a listener's own bug */
    }
  }

  // Whatever came in, by where Chrome connected for it: as the runner's _judge_response does.
  async judgeResponse({ type, frameId, loaderId, response }, own, { hop = false } = {}) {
    const url = String(response?.url ?? "");
    if (!/^https?:\/\//i.test(url)) return;
    const mainDocument = own && type === "Document" && frameId === this.mainFrameId;
    const ip = response.remoteIPAddress || null;
    this.checking += 1;
    let verdict;
    try {
      verdict = await responseVerdict(response, { hop, ...this.policy() });
    } finally {
      this.checking -= 1;
    }
    const document = mainDocument ? loaderId : this.currentLoaderId;
    if (mainDocument) {
      this.recordDocument(loaderId, url, verdict.ok ? null : verdict.error, !hop && Boolean(ip));
    } else if (!verdict.ok) this.taint(document, verdict.error);
  }

  async onWebSocket({ url }) {
    this.checking += 1;
    try {
      const verdict = await this.verdictFor(url);
      if (!verdict.ok)
        this.taint(null, `the page opened a WebSocket the agent may not: ${verdict.error}`);
    } finally {
      this.checking -= 1;
    }
  }

  // A child frame or worker waits for this before it runs; one that can't be held stays paused.
  // A paused child answers only Chrome's browser-side commands (Fetch, auto-attach), and a
  // queued Network.enable holds back everything after it, so it is sent once the child runs.
  // Its requests are held from the start; only responses before that reply go unjudged.
  async guardChild({ sessionId, targetInfo = {}, waitingForDebugger }) {
    const type = targetInfo.type;
    this.children.set(sessionId, { targetId: targetInfo.targetId, type });
    try {
      if (!PAGE_FETCHED_TYPES.has(type)) await this.send("Fetch.enable", FETCH_PATTERNS, sessionId);
      await this.send("Target.setAutoAttach", AUTO_ATTACH, sessionId);
      if (waitingForDebugger) await this.send("Runtime.runIfWaitingForDebugger", {}, sessionId);
      await this.send("Network.enable", {}, sessionId);
    } catch (error) {
      // One that went (its detach came first) has nothing left to hold.
      if (!this.children.has(sessionId)) return;
      this.unguarded.add(sessionId);
      this.log(`Mac Chrome couldn't guard a ${type ?? "child"} of an agent tab: ${error.message}`);
    }
  }

  stop() {
    this.ended = true;
    this.page.removeListener("message", this.onMessage);
  }
}

module.exports = {
  CHECKING_ERROR,
  requestVerdict,
  responseVerdict,
  guardBrowserWorker,
  MacChromeWatch,
  UNGUARDED_ERROR,
  UNSEEN_ERROR,
  WATCH_ENDED_ERROR,
};
