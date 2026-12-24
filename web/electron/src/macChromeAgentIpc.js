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
// (macChromeWatch.js). That policy needs nothing of the session's host: the
// Mac's loopback is always allowed, and other private addresses never.

const { createMacChromeAgent, EXPIRED_ERROR, LATE_ERROR } = require("./macChromeAgent");
const { runStep } = require("./macChromeStep");
const { isLoopbackPreviewUrl } = require("./browserUrlPolicy");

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

const NO_CONSENT_ERROR = "this session's agent may not use your Mac's Chrome";
// An older web app sends the session's host (`hostOptions`); a newer one, seeing
// `loopbackAnyHost`, doesn't. The older one takes a localhost page that loads as proof that
// the session's host is its managed host, which on Mac Chrome is no longer so: it gets that
// navigation run in its embedded browser instead, by its own rule.
const LEGACY_LOCALHOST_ERROR =
  "this web app is older than the desktop's Mac Chrome; reload it to open localhost there";
const WINDOW_CLOSED_ERROR = "the window that asked for this browser action closed";

function userIdOf(args) {
  const userId = args?.userId;
  return typeof userId === "string" && userId && userId.length <= USER_ID_MAX ? userId : "local";
}

function registerMacChromeAgentIpc(
  host,
  { ipcMain, BrowserWindow, resolveHost, resolveProxy, log = () => {} },
) {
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
      // Each side effect of the step goes out only while it still holds its grant and its time,
      // and its window is open: checked as each DevTools command is sent (macChromeStep.js).
      const refusal = () => {
        if (!granted()) return NO_CONSENT_ERROR;
        if (Date.now() >= deadlineAt) return LATE_ERROR;
        if (event.sender?.isDestroyed?.() === true) return WINDOW_CLOSED_ERROR;
        return null;
      };
      const result = await runStep(refusal, () => runOp(agent, sessionId, args, deadlineAt));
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

  async function runOp(agent, sessionId, args, deadlineAt) {
    switch (args.op) {
      case "navigate": {
        const url = String(args.url ?? "");
        if (args.hostOptions && typeof args.hostOptions === "object" && isLoopbackPreviewUrl(url)) {
          return { ok: false, error: LEGACY_LOCALHOST_ERROR, unavailable: true };
        }
        return await agent.navigate(sessionId, url, { deadlineAt });
      }
      case "screenshot":
        return await agent.screenshot(sessionId, { deadlineAt });
      case "perform":
        return await agent.perform(sessionId, String(args.action ?? ""), args.params ?? {}, {
          deadlineAt,
        });
      case "tabs":
        return await agent.tabs(sessionId, args.params ?? {}, { deadlineAt });
      default:
        return { ok: false, error: `Unknown Mac Chrome operation ${String(args.op)}` };
    }
  }
}

module.exports = { registerMacChromeAgentIpc, sessionIdOf, userIdOf };
