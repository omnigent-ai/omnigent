"use strict";

// The renderer's IPC for agent actions on the desktop's Mac Chrome: this
// device's id, whether Chrome can run here, the session's consent, and the
// actions themselves. Only main's native dialog can allow a session; each
// action must carry the server's claim for it and still have time left.
//
// Trust model. Main never calls the server (the renderer holds the sign-in and
// knows which replica has the session), so what an action carries is the
// renderer's word: its claim token, user, step, deadline, and whether the
// server picked this device or the session is eligible at all. Main checks
// their shape, never their truth. So none of them is a security boundary: any
// script running in the server's web app can make up actions for any session
// the user allowed (and used in the last 90 days). The single-use key stops an
// action running twice; it doesn't authorize one. What holds is: the sender
// must be a server window's own top frame, only main's dialog can allow a
// session, and every page the agent sees is held to the navigation policy
// (macChromeWatch.js).

const { randomUUID } = require("node:crypto");
const { createMacChromeAgent, EXPIRED_ERROR, LATE_ERROR } = require("./macChromeAgent");
const { runStep } = require("./macChromeStep");
const {
  SESSION_HOST_PROTOCOL,
  SSH_PREVIEW_PROTOCOL,
  TRUSTED_REMOTE_PREVIEW_PROTOCOL,
  hasHostLocalAccess,
} = require("./hostIdentity");

const SESSION_ID_RE = /^[A-Za-z0-9_-]{1,128}$/;
const TOKEN_RE = /^[A-Za-z0-9._~:-]{1,256}$/;
const USER_ID_MAX = 256;
const MAX_RUN_ACTIONS = 512;
// The server waits this long for an action's result after its claim; nothing runs later.
const MAX_ACTION_MS = 30 * 1000;
const OPS = new Set(["navigate", "screenshot", "perform", "tabs"]);

function sessionIdOf(args) {
  const sessionId = args?.sessionId;
  if (typeof sessionId !== "string" || !SESSION_ID_RE.test(sessionId)) {
    throw new Error("A valid sessionId is required");
  }
  return sessionId;
}

// The renderer's routing hints for the session's host, as it sends them to the in-app browser.
// The managed-host pair goes to the in-app browser's recovery and hint hooks by position.
const HOST_OPTION_KEYS = [
  "sessionHostProtocol",
  "sshPreviewProtocol",
  "trustedRemotePreviewProtocol",
  "sourceHostId",
  "sourceSshTarget",
  "rememberedHostId",
  "sourceIsManagedHost",
];

function hostOptionsOf(args) {
  const given = args?.hostOptions;
  if (!given || typeof given !== "object") return {};
  return Object.fromEntries(
    HOST_OPTION_KEYS.filter((key) => key in given).map((key) => [key, given[key]]),
  );
}

const NO_CONSENT_ERROR = "this session's agent may not use your Mac's Chrome";
const WINDOW_CLOSED_ERROR = "the window that asked for this browser action closed";

function userIdOf(args) {
  const userId = args?.userId;
  return typeof userId === "string" && userId && userId.length <= USER_ID_MAX ? userId : "local";
}

function registerMacChromeAgentIpc(
  host,
  { ipcMain, BrowserWindow, resolveHost, resolveProxy, localhost = {}, log = () => {} },
) {
  /**
   * The session's localhost rule for an action: exactly the in-app browser's. Main builds the
   * agent context from the renderer's host hints and decides from its own records whether
   * that host may open localhost (`localhost` is main.js's shared hooks). Without them, never.
   */
  function localhostPolicy(event, hostOptions) {
    const context = localhost.getAgentContextForEvent?.(event, hostOptions) ?? {};
    return {
      // Asked again for every request and response, as the in-app browser asks per request: a
      // trusted host the user removes, or a window that closes, stops localhost at once.
      allowsLocalhost: () => {
        try {
          return localhost.allowsLocalhost?.(event, context) === true;
        } catch {
          return false;
        }
      },
      sourceHostId: typeof context.sourceHostId === "string" ? context.sourceHostId : null,
      hostLocal: hasHostLocalAccess(context),
      // What a successful in-app navigation reports of its host (browserIpc.js): the relay
      // remembers a managed host only when the session's host is neither of the previews.
      hostMarkers: {
        ...(context.hostIsThisMachine === true ? { hostIsThisMachine: true } : {}),
        ...(context.hostIsSshPreview ? { sshPreviewHost: true } : {}),
        ...(context.hostIsTrustedRemotePreview ? { trustedRemotePreviewHost: true } : {}),
      },
    };
  }

  /**
   * Navigate, and if the session's host may not open localhost yet, recover as the in-app
   * browser does (browserIpc.js): reconnect a managed host, or ask the user to allow the SSH preview or
   * trust the host. An allowed one tells the renderer to check the session's host and retry.
   */
  async function navigateWithLocalhostRecovery(
    event,
    agent,
    sessionId,
    url,
    deadlineAt,
    hostOptions,
  ) {
    const policy = localhostPolicy(event, hostOptions);
    let result = await agent.navigate(sessionId, url, { deadlineAt, policy });
    if (result.ok) return { ...result, ...policy.hostMarkers };
    if (result.localhostBlocked !== true) return result;
    let recovered;
    let recoveryRequested = false;
    try {
      recovered =
        (await localhost.recoverAgentNavigationForEvent?.(
          event,
          url,
          hostOptions.sourceHostId,
          hostOptions.rememberedHostId,
          hostOptions.sourceIsManagedHost,
          () => {
            recoveryRequested = true;
          },
        )) === true;
    } catch {
      recovered = false;
    }
    let allowed = false;
    if (!recovered && hostOptions.sessionHostProtocol === SESSION_HOST_PROTOCOL) {
      try {
        if (hostOptions.sshPreviewProtocol === SSH_PREVIEW_PROTOCOL) {
          allowed =
            (await localhost.requestPreviewHostForEvent?.(event, url, hostOptions)) === true;
        }
        if (
          !allowed &&
          !recoveryRequested &&
          hostOptions.trustedRemotePreviewProtocol === TRUSTED_REMOTE_PREVIEW_PROTOCOL
        ) {
          allowed =
            (await localhost.requestTrustedRemoteHostForEvent?.(event, url, hostOptions)) === true;
        }
      } catch {
        allowed = false;
      }
    }
    if (allowed) {
      // Consent may outlive a session-host change; the renderer must resolve it again.
      return {
        ok: false,
        retryWithFreshHost: true,
        navigationRetryToken: randomUUID(),
        error: "Localhost access allowed; refresh the session host before retrying.",
      };
    }
    if (recovered) {
      const recoveredPolicy = localhostPolicy(event, hostOptions);
      result = await agent.navigate(sessionId, url, { deadlineAt, policy: recoveredPolicy });
      if (result.ok) return { ...result, ...recoveredPolicy.hostMarkers };
    }
    const hint = localhost.getAgentNavigationHintForEvent?.(
      event,
      url,
      hostOptions.sourceHostId,
      hostOptions.rememberedHostId,
      hostOptions.sourceIsManagedHost,
      result.localhostBlocked === true,
      hostOptions.trustedRemotePreviewProtocol,
    );
    const { localhostBlocked: _blocked, ...answer } = result;
    return hint ? { ...answer, error: `${answer.error} ${hint}` } : answer;
  }

  const agents = new WeakMap();
  // Claims seen, by server, session and action: the deadline their first step fixed and their last step.
  const claims = new Map();

  function agentOn(connection, tabs, server) {
    let agent = agents.get(connection);
    if (!agent) {
      agent = createMacChromeAgent(connection, tabs, {
        resolveHost,
        resolveProxy,
        // The viewer says why a page in an agent's tab didn't load.
        onBlocked: (blocked) =>
          host.events.emit("agent-tab-blocked", {
            server,
            sessionId: tabs.ownerOf(blocked.targetId),
            ...blocked,
          }),
        log,
      });
      agents.set(connection, agent);
    }
    return agent;
  }

  // The agent takes each Chrome connection as it opens: a service worker Chrome started before
  // its hold can't be held later, even after a restart, so nothing may run before it.
  host.events.on("connection", ({ connection, tabs, server }) => agentOn(connection, tabs, server));

  async function agentFor(owner, server) {
    const { connection, tabs } = await host.tabsFor(owner);
    return agentOn(connection, tabs, server);
  }

  /** The deadline this step of a claim runs to, or null when it already ran: steps only go forward. */
  function spend(server, sessionId, { actionId, step, deadlineAt, grant }) {
    const key = `${server}|${sessionId}|${actionId}`;
    const claim = claims.get(key);
    if (claim && step <= claim.step) return { error: "that browser action already ran" };
    // A claim runs under its first step's grant: a revoke ends it, even once allowed again.
    if (claim && claim.grant !== grant) return { error: NO_CONSENT_ERROR };
    // The first step fixes it, at most the server's wait for the result: the renderer can't extend it.
    const fixed = claim?.deadlineAt ?? Math.min(deadlineAt, Date.now() + MAX_ACTION_MS);
    claims.delete(key);
    claims.set(key, { step, deadlineAt: fixed, grant });
    if (claims.size > MAX_RUN_ACTIONS) claims.delete(claims.keys().next().value);
    return { deadlineAt: fixed };
  }

  ipcMain.handle("omnigent:mac-chrome:device-id", (event) => {
    host.serverOf(event);
    return host.deviceId();
  });

  ipcMain.handle("omnigent:mac-chrome:available", (event) => {
    host.serverOf(event);
    return host.available();
  });

  ipcMain.handle("omnigent:mac-chrome:consent", async (event, args) => {
    const server = host.serverOf(event);
    const sessionId = sessionIdOf(args);
    switch (args?.op) {
      case "get":
        return host.consent.get(server, sessionId) ?? null;
      // Allowing is only ever the user's answer to main's own dialog; `again` re-asks after a no.
      case "ask":
        return host.consent.ask(server, sessionId, {
          window: BrowserWindow.fromWebContents(event.sender) ?? undefined,
          sessionTitle:
            typeof args.sessionTitle === "string" ? args.sessionTitle.slice(0, 120) : undefined,
          again: args.again === true,
        });
      case "revoke":
        return host.consent.revoke(server, sessionId);
      default:
        throw new Error(`Unknown consent operation ${String(args?.op)}`);
    }
  });

  ipcMain.handle("omnigent:mac-chrome:agent", async (event, args) => {
    try {
      const server = host.serverOf(event);
      const sessionId = sessionIdOf(args);
      // Main re-checks what the renderer did: no consent, no Chrome.
      if (!host.consent.use(server, sessionId)) return { ok: false, error: NO_CONSENT_ERROR };
      // The grant this step runs under: a revoke while it waits (Chrome starting) ends it.
      const grant = host.consent.generation(server, sessionId);
      const granted = () => host.consent.holds(server, sessionId, grant);
      // Shaped like the server's claim; main can't check it with the server (see the top).
      const { actionId, claimToken } = args ?? {};
      if (
        typeof actionId !== "string" ||
        !TOKEN_RE.test(actionId) ||
        typeof claimToken !== "string" ||
        !TOKEN_RE.test(claimToken)
      ) {
        return {
          ok: false,
          error: "an action needs the server's claim to run on the Mac's Chrome",
        };
      }
      if (!OPS.has(args.op)) {
        return { ok: false, error: `Unknown Mac Chrome operation ${String(args.op)}` };
      }
      const step = Number(args.step ?? 1);
      const requestedDeadline = Number(args.deadlineAt);
      if (!Number.isInteger(step) || step < 1 || !Number.isFinite(requestedDeadline)) {
        return { ok: false, error: "an action needs its step and deadline" };
      }
      if (Date.now() >= requestedDeadline) return { ok: false, error: EXPIRED_ERROR };
      const spent = spend(server, sessionId, {
        actionId,
        step,
        deadlineAt: requestedDeadline,
        grant,
      });
      if (spent.error) return { ok: false, error: spent.error };
      const { deadlineAt } = spent;
      if (Date.now() >= deadlineAt) return { ok: false, error: EXPIRED_ERROR };
      const owner = host.ownerFor(event, userIdOf(args));
      owner.touch();
      const agent = await agentFor(owner, server);
      if (!granted()) return { ok: false, error: NO_CONSENT_ERROR };
      const hostOptions = hostOptionsOf(args);
      const policy = () => localhostPolicy(event, hostOptions);
      // Each side effect of the step goes out only while it still holds its grant and its time,
      // and its window is open: checked as each DevTools command is sent (macChromeStep.js).
      const refusal = () => {
        if (!granted()) return NO_CONSENT_ERROR;
        if (Date.now() >= deadlineAt) return LATE_ERROR;
        if (event.sender?.isDestroyed?.() === true) return WINDOW_CLOSED_ERROR;
        return null;
      };
      const result = await runStep(refusal, () =>
        runOp(event, agent, sessionId, args, deadlineAt, hostOptions, policy),
      );
      // Nor does what it found reach a session whose grant ended meanwhile.
      return granted() ? result : { ok: false, error: NO_CONSENT_ERROR };
    } catch (error) {
      // The owner's and host's own errors (no Chrome, a crash loop backing off with its cause,
      // the user's sign-in window, too many users, a stop) mean Chrome never ran this step: the
      // relay runs it embedded, and the agent is told why.
      if (typeof error?.reason === "string") {
        return { ok: false, error: error.message, unavailable: true };
      }
      return { ok: false, error: error?.message ?? String(error) };
    }
  });

  async function runOp(event, agent, sessionId, args, deadlineAt, hostOptions, policy) {
    switch (args.op) {
      case "navigate":
        return await navigateWithLocalhostRecovery(
          event,
          agent,
          sessionId,
          String(args.url ?? ""),
          deadlineAt,
          hostOptions,
        );
      case "screenshot":
        return await agent.screenshot(sessionId, { deadlineAt, policy: policy() });
      case "perform":
        return await agent.perform(sessionId, String(args.action ?? ""), args.params ?? {}, {
          deadlineAt,
          policy: policy(),
        });
      case "tabs":
        return await agent.tabs(sessionId, args.params ?? {}, { deadlineAt, policy: policy() });
      default:
        return { ok: false, error: `Unknown Mac Chrome operation ${String(args.op)}` };
    }
  }
}

module.exports = { registerMacChromeAgentIpc, sessionIdOf, userIdOf };
