/** Browser MCP relay hook — runs agent-issued browser actions against the
 *  Electron WebContentsView via a claim-first protocol: on a
 *  `browser.action_request` SSE event every renderer races to CLAIM the action
 *  (atomic CAS on the server), and only the `{claimed:true, claim_token}` winner
 *  dispatches to `window.omnigentDesktop.browser*` and POSTs the result back
 *  with its token — so multiple windows can't double-execute.
 *  Gated on `supportsBrowser()`: without a WebContentsView the hook registers
 *  nothing and actions time out cleanly (no headless fallback). An older
 *  desktop build that predates the `browser*` bridge is treated as unsupported,
 *  so the relay never claims an action it couldn't fulfill. */
import {
  bindSessionIfUnbound,
  MAC_CHROME_REVOKED_ERROR,
  macChromeBridge,
  macChromeDeviceId,
  macChromeRevoked,
  noteEmbeddedFallback,
  notifyMacChromeAction,
  routedByRelay,
  sessionBinding,
  type MacChromeAgentRequest,
  type MacChromeBridge,
} from "@/lib/macChrome";
import { useEffect } from "react";
import { emitBrowserActionSettled, onBrowserActionRequest } from "@/lib/browserActionBus";
import type { BrowserActionRequestEvent } from "@/lib/events";
import {
  SESSION_HOST_PROTOCOL,
  SSH_PREVIEW_PROTOCOL,
  TRUSTED_REMOTE_PREVIEW_PROTOCOL,
  supportsBrowser,
  type BrowserHostOptions,
} from "@/lib/nativeBridge";
import { fetchSessionHostId } from "@/lib/fetchSessionHostId";
import {
  isLoopbackPreviewUrl,
  previewHostOptions,
  withPreviewHostRetry,
} from "@/lib/previewHostOptions";
import { browserViewOwnerId } from "@/lib/browserTabs";
import { authenticatedFetch, getCurrentUserId } from "@/lib/identity";
import { useQueryClient } from "@tanstack/react-query";
import { loadOnce } from "@/lib/loadOnce";
import { isArcaHost, readArcaHostId, writeArcaHostId } from "@/lib/arcaHost";
import { navigatesAgentBrowser } from "@/components/BrowserPane/agentTools/actionKinds";
import { actionData } from "@/components/BrowserPane/agentTools/actionData";
import {
  AGENT_ACTION_EXPIRED_ERROR,
  agentActionDeadlineBeforeClaim,
} from "@/components/BrowserPane/agentTools/deadline";
import type { Host } from "@/hooks/useHosts";

/** Subset of `window.omnigentDesktop` the relay calls (typed locally, not via
 *  nativeBridge). All optional — an older shell may predate the feature, so the
 *  relay feature-detects before calling. */
interface BrowserDesktopBridge {
  browserOpenOrNavigate?: (
    conversationId: string,
    url: string,
    bounds?: unknown,
    opts?: BrowserHostOptions & {
      force?: boolean;
      agent?: boolean;
      rememberedArcaHostId?: string;
      sourceIsArcaHost?: boolean;
    },
  ) => Promise<{
    ok: boolean;
    created?: boolean;
    hostIsThisMachine?: boolean;
    sshPreviewHost?: boolean;
    trustedRemotePreviewHost?: boolean;
    error?: string;
  }>;
  browserHasView?: (conversationId: string) => Promise<{
    exists: boolean;
    hostIsThisMachine?: boolean;
    sshPreviewHost?: boolean;
    trustedRemotePreviewHost?: boolean;
  }>;
  browserScreenshot?: (
    conversationId: string,
    opts?: BrowserHostOptions,
  ) => Promise<{ ok: boolean; dataUrl?: string; error?: string }>;
  /** @deprecated Compatibility with pre-typed desktops until v0.21. */
  browserExecute?: (
    conversationId: string,
    script: string,
    opts?: BrowserHostOptions,
  ) => Promise<{ ok: boolean; result?: string; error?: string }>;
  browserPerformAction?: (
    conversationId: string,
    action: "snapshot" | "click" | "type",
    args?: Record<string, unknown>,
    opts?: BrowserHostOptions,
  ) => Promise<{ ok: boolean; result?: string; error?: string }>;
}

function getBrowserDesktop(): BrowserDesktopBridge | null {
  if (!supportsBrowser()) return null;
  const w = window as unknown as { omnigentDesktop?: BrowserDesktopBridge };
  return w.omnigentDesktop ?? null;
}

/** The shape the relay POSTs back to the server as the action `result`. Normalized
 *  so the backend/tool layer can branch on `ok` alone. */
// Loaded only where there's a browser to drive (the desktop app), so the web
// app never downloads them. The relay starts loading the actions when it
// registers, so the first action needn't wait.
const loadRelayActions = loadOnce(() => import("@/components/BrowserPane/agentTools/relayActions"));
const loadActionScript = loadOnce(() => import("../../electron/src/browserActionScript.mjs"));

/** What the agent hears when the app can't load the code to run its action. */
export const RELAY_LOAD_ERROR =
  "the desktop app couldn't load its browser tools (it may have been updated); reload the window and try again";

interface ActionResult {
  ok: boolean;
  error?: string;
  data?: Record<string, unknown>;
  data_url?: string;
  /** Why an action the session's Mac Chrome was to run ran in the embedded browser instead. */
  notice?: string;
}

async function performAction(
  desktop: BrowserDesktopBridge,
  conversationId: string,
  action: "snapshot" | "click" | "type",
  args?: Record<string, unknown>,
  opts?: BrowserHostOptions,
) {
  if (desktop.browserPerformAction) {
    return opts
      ? desktop.browserPerformAction(conversationId, action, args, opts)
      : desktop.browserPerformAction(conversationId, action, args);
  }
  // Pre-typed desktops retain their existing executor until the v0.21 transition.
  if (desktop.browserExecute) {
    const { buildBrowserActionScript, LEGACY_SNAPSHOT_JS } = await loadActionScript();
    // Such a desktop accepts only the templates it knows: its snapshot is the frozen one.
    const script =
      action === "snapshot" ? LEGACY_SNAPSHOT_JS : buildBrowserActionScript(action, args);
    return opts
      ? desktop.browserExecute(conversationId, script, opts)
      : desktop.browserExecute(conversationId, script);
  }
  return { ok: false, error: "this desktop shell does not support the browser pane" };
}

/** Execute one claimed action against the conversation's WebContentsView.
 *  `conversationId` targets the right view; `desktop` is the (feature-detected)
 *  bridge. Returns a normalized `ActionResult` — never throws (the outer catch
 *  converts any in-page/IPC error to `{ok:false, error}`). */
async function dispatch(
  conversationId: string,
  action: string,
  args: Record<string, unknown>,
  desktop: BrowserDesktopBridge,
  sourceHostId: string | null,
  rememberedArcaHostId: string | null,
  sourceIsArcaHost: boolean,
  readHostOptions?: BrowserHostOptions,
): Promise<ActionResult> {
  try {
    switch (action) {
      case "navigate": {
        const url = String(args.url ?? "");
        if (!url) return { ok: false, error: "url is required" };
        if (!desktop.browserOpenOrNavigate) {
          return { ok: false, error: "this desktop shell does not support the browser pane" };
        }
        // force: honor the explicit agent nav even on same-URL. agent: mark it
        // model-issued so the registry applies the scheme/host allowlist (Risk).
        const options = {
          force: true,
          agent: true,
          ...(await previewHostOptions(sourceHostId, url)),
          ...(rememberedArcaHostId ? { rememberedArcaHostId } : {}),
          ...(sourceIsArcaHost ? { sourceIsArcaHost: true } : {}),
        };
        const r = await withPreviewHostRetry(
          browserViewOwnerId(conversationId),
          sourceHostId,
          (retryOptions) =>
            desktop.browserOpenOrNavigate!(conversationId, url, undefined, {
              ...options,
              ...retryOptions,
            }),
        );
        if (!r?.ok) return { ok: false, error: r?.error ?? "navigate failed" };
        if (
          isLoopbackPreviewUrl(url) &&
          r.sshPreviewHost !== true &&
          r.trustedRemotePreviewHost !== true &&
          sourceHostId &&
          rememberedArcaHostId &&
          sourceHostId !== rememberedArcaHostId
        ) {
          // Main only approves this after consent captures the source host.
          writeArcaHostId(sourceHostId);
        }
        return { ok: true, data: { final_url: url } };
      }
      case "screenshot": {
        if (!desktop.browserScreenshot) {
          return { ok: false, error: "this desktop shell does not support the browser pane" };
        }
        const r = readHostOptions
          ? await desktop.browserScreenshot(conversationId, readHostOptions)
          : await desktop.browserScreenshot(conversationId);
        if (!r?.ok || !r.dataUrl) return { ok: false, error: r?.error ?? "No browser open" };
        return { ok: true, data_url: r.dataUrl };
      }
      case "snapshot": {
        const r = await performAction(
          desktop,
          conversationId,
          "snapshot",
          undefined,
          readHostOptions,
        );
        if (!r?.ok) return { ok: false, error: r?.error ?? "snapshot failed" };
        try {
          const parsed = JSON.parse(r.result ?? "{}") as Record<string, unknown>;
          return { ok: true, data: parsed };
        } catch (e) {
          return { ok: false, error: `snapshot parse failed: ${(e as Error).message}` };
        }
      }
      case "click": {
        const r = await performAction(desktop, conversationId, "click", args, readHostOptions);
        if (!r?.ok) return { ok: false, error: r?.error ?? "click failed" };
        return { ok: true };
      }
      case "type": {
        const r = await performAction(desktop, conversationId, "type", args, readHostOptions);
        if (!r?.ok) return { ok: false, error: r?.error ?? "type failed" };
        return { ok: true };
      }
      default:
        return { ok: false, error: `Unknown browser action: ${action}` };
    }
  } catch (e) {
    return { ok: false, error: (e as Error).message };
  }
}

const MAC_CHROME_CORE_ACTIONS = new Set(["navigate", "screenshot", "snapshot", "click", "type"]);

/**
 * Run a claimed action on the session's Mac Chrome tab, shaped as the embedded
 * browser's results. `unavailable` says Chrome can't run here (not installed,
 * say), so the action should run in the embedded browser instead.
 */
export async function runOnMacChrome(
  mac: MacChromeBridge,
  sessionId: string,
  action: string,
  args: Record<string, unknown>,
  {
    actionId,
    claimToken,
    deadlineAt,
    legacyHost = null,
  }: {
    actionId: string;
    claimToken: string;
    deadlineAt: number;
    /**
     * The session's host, for a desktop that decides localhost by it (one without
     * `loopbackAnyHost`): sent as the in-app browser gets it. A newer desktop needs none.
     */
    legacyHost?: {
      sourceHostId: string | null;
      rememberedHostId: string | null;
      sourceIsManagedHost: boolean;
    } | null;
  },
): Promise<{ result: ActionResult; unavailable: boolean }> {
  let unavailable = false;
  let step = 0;
  const notices = new Set<string>();
  const userId = getCurrentUserId() ?? "local";
  const readHostOptions: BrowserHostOptions | undefined = legacyHost
    ? {
        sessionHostProtocol: SESSION_HOST_PROTOCOL,
        sshPreviewProtocol: SSH_PREVIEW_PROTOCOL,
        trustedRemotePreviewProtocol: TRUSTED_REMOTE_PREVIEW_PROTOCOL,
        sourceHostId: legacyHost.sourceHostId,
      }
    : undefined;
  const call = async (
    request: Omit<
      MacChromeAgentRequest,
      "actionId" | "claimToken" | "userId" | "deadlineAt" | "hostOptions"
    >,
    hostOptions: BrowserHostOptions | undefined = readHostOptions,
  ) => {
    step += 1;
    const answer = await mac.agent({
      ...request,
      actionId,
      claimToken,
      userId,
      step,
      deadlineAt,
      ...(hostOptions ? { hostOptions } : {}),
    });
    if (answer.unavailable) unavailable = true;
    if (answer.notice) notices.add(answer.notice);
    return answer;
  };
  try {
    const perform = (name: string, params?: Record<string, unknown>) =>
      call({ sessionId, op: "perform", action: name, params: params ?? {} });
    // The desktop primitives `dispatch` calls, pointed at the Mac's Chrome. Its policy needs
    // nothing of the session's host (the Mac's loopback is always allowed), unless the desktop
    // predates that and decides localhost by the host, as the in-app browser does.
    const macDesktop: BrowserDesktopBridge = {
      browserOpenOrNavigate: (_id, url, _bounds, options) =>
        call(
          { sessionId, op: "navigate", url },
          legacyHost && readHostOptions
            ? {
                ...readHostOptions,
                ...options,
                ...(legacyHost.rememberedHostId
                  ? { rememberedHostId: legacyHost.rememberedHostId }
                  : {}),
                ...(legacyHost.sourceIsManagedHost ? { sourceIsManagedHost: true } : {}),
              }
            : undefined,
        ),
      browserScreenshot: () => call({ sessionId, op: "screenshot" }),
      browserPerformAction: (_id, name, params) => perform(name, params),
    };
    // Relay provenance is the relay's; the Mac's Chrome takes trusted input, as host Chrome does.
    const { provenance: _fromModel, ...modelArgs } = args;
    const provenance = { sourceHostId: null, realInput: action === "type" };
    let result: ActionResult;
    if (MAC_CHROME_CORE_ACTIONS.has(action)) {
      const sent =
        action === "click" || action === "type" ? { ...modelArgs, provenance } : modelArgs;
      // No session host for a newer desktop: nothing of it applies on the Mac, and nothing is
      // remembered from it.
      // An older desktop gets the session's host, but nothing is remembered from what the Mac
      // opened either: its localhost is the Mac's, which says nothing of the session's host.
      result = legacyHost
        ? await dispatch(
            sessionId,
            action,
            sent,
            macDesktop,
            legacyHost.sourceHostId,
            null,
            legacyHost.sourceIsManagedHost,
            readHostOptions,
          )
        : await dispatch(sessionId, action, sent, macDesktop, null, null, false);
    } else if (action === "tabs") {
      const r = await call({ sessionId, op: "tabs", params: modelArgs });
      result = r.ok
        ? { ok: true, ...(r.data ? { data: r.data } : {}) }
        : { ok: false, error: r.error };
    } else {
      const r = await perform(action, { ...modelArgs, provenance });
      if (!r?.ok) {
        result = { ok: false, error: r?.error ?? `${action} failed` };
      } else {
        // Shaped as the embedded browser's results are.
        const data = actionData(r.result);
        result = data ? { ok: true, data } : { ok: true };
      }
    }
    const notice = [...notices].join(" ");
    return { result: notice ? { ...result, notice } : result, unavailable };
  } catch (e) {
    return { result: { ok: false, error: (e as Error).message }, unavailable };
  }
}

// The consent dialog this window showed for a session: its answer while open, then "asked".
const macChromeAsks = new Map<string, Promise<boolean> | "asked">();

/** What offering this desktop's Mac Chrome for one action of an unbound session came to. */
export interface MacChromeOffer {
  /**
   * Whether the user is asked, once the checks before the dialog are done: "ask" when the
   * dialog shows (or already shows, for another action), else the answer already known.
   */
  preflight: Promise<"ask" | boolean>;
  /** The user's answer, saved or from the dialog: true when they allow it. */
  answer: Promise<boolean>;
  /**
   * After an Allow, the generation of this device's binding of the session, which the
   * action's lease is promoted under; null when it couldn't be bound here.
   */
  binding: Promise<string | null>;
}

/**
 * Offer this desktop's Mac Chrome for a session no desktop runs yet: only to its owner,
 * only where Chrome can run, and with the dialog at most once per session and window
 * (later actions while it is open hear its answer). A saved Allow binds without asking, so
 * an Allow that came after the dialog's own time ran out, or after a reload, still binds the
 * session on its next action. The bind never takes a session another Mac holds, so an old
 * answer never moves one the user bound elsewhere meanwhile; it persists for later actions
 * even when the action that asked has run out of time.
 */
export function offerMacChrome(
  mac: MacChromeBridge,
  sessionId: string,
  deviceId: string,
): MacChromeOffer {
  const preflight = (async (): Promise<"ask" | boolean> => {
    const saved = await mac.consent(sessionId, "get").catch(() => false);
    if (saved === false) return false;
    if (mac.available && !(await mac.available().catch(() => ({ ok: false }))).ok) return false;
    if (saved === true) return true;
    // Owned by this user and not another Mac's, or nothing to ask.
    const bound = await sessionBinding(sessionId);
    if (bound === undefined || (bound !== null && bound !== deviceId)) return false;
    return macChromeAsks.get(sessionId) === "asked" ? false : "ask";
  })().catch(() => false);
  const answer = preflight.then((known) => {
    if (known !== "ask") return known;
    const asked = macChromeAsks.get(sessionId);
    if (asked === "asked") return false;
    if (asked) return asked;
    const ask = mac
      .consent(sessionId, "ask")
      .then((allowed) => allowed === true)
      .catch(() => false)
      .finally(() => macChromeAsks.set(sessionId, "asked"));
    macChromeAsks.set(sessionId, ask);
    return ask;
  });
  const binding = answer.then(async (allowed) => {
    if (!allowed) return null;
    const bound = await bindSessionIfUnbound(sessionId, deviceId);
    // Nothing else: a server without the conditional bind leaves the session as it is.
    return bound.kind === "bound" ? bound.generation : null;
  });
  return { preflight, answer, binding };
}

/**
 * Promote this window's embedded lease on an action of a session no desktop was bound to
 * when it was issued, to this device's Mac Chrome, just before running it there. A
 * `mac_chrome` claim can't take such an action (it names the binding the action was issued
 * under), so the server decides here, against the live session: still on, still the owner's
 * alone, and still bound to this device under the binding this window made. Null when
 * promoted, else why not (a `MacChromeRefusal`), and the action runs embedded.
 */
async function promoteToMacChrome(
  sessionId: string,
  actionId: string,
  {
    claimToken,
    deviceId,
    generation,
  }: { claimToken: string; deviceId: string; generation: string },
): Promise<string | null> {
  try {
    const response = await authenticatedFetch(
      `/v1/sessions/${encodeURIComponent(sessionId)}/browser/action_promote/${encodeURIComponent(actionId)}`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ claim_token: claimToken, device_id: deviceId, generation }),
      },
    );
    if (!response.ok) return "unreachable";
    const body = (await response.json()) as { promoted?: boolean; refused?: string };
    if (body?.promoted === true) return null;
    return typeof body?.refused === "string" ? body.refused : "unreachable";
  } catch {
    return "unreachable";
  }
}

/** POST the atomic claim FIRST. The server does a check-and-set: the winning
 *  renderer gets `{claimed:true, claim_token}`; losers get `{claimed:false}`
 *  and drop the action. Returns the claim token, or null when this renderer did
 *  not win (or the claim call failed — treat as "not ours"). */
async function claimAction(
  conversationId: string,
  actionId: string,
  executor?: { executor: "mac_chrome"; device_id: string },
  onRefused?: (reason: string) => void,
): Promise<string | null> {
  try {
    const resp = await authenticatedFetch(
      `/v1/sessions/${encodeURIComponent(conversationId)}/browser/action_claim/${encodeURIComponent(actionId)}`,
      {
        method: "POST",
        // Other windows race for the same claim, and one late after a 429 has lost it anyway.
        retryRateLimited: false,
        ...(executor
          ? { headers: { "Content-Type": "application/json" }, body: JSON.stringify(executor) }
          : {}),
      },
    );
    if (!resp.ok) return null;
    const body = (await resp.json()) as {
      claimed?: boolean;
      claim_token?: string;
      refused?: string;
    };
    if (body?.claimed && typeof body.claim_token === "string") return body.claim_token;
    if (typeof body?.refused === "string") onRefused?.(body.refused);
    return null;
  } catch (e) {
    console.warn("[browser-relay] claim failed", e);
    return null;
  }
}

/** Why the server didn't let the session's Mac Chrome run an action, for the agent. */
export function macChromeRefusalNotice(reason: string): string {
  const why =
    reason === "shared"
      ? "only a session its owner doesn't share runs on the owner's Mac Chrome"
      : reason === "not_owner"
        ? "only the session's owner's desktop runs it on their Mac Chrome"
        : reason === "turned_off"
          ? "the server has the Mac's Chrome turned off"
          : reason === "binding_changed" || reason === "wrong_device" || reason === "not_bound"
            ? "the session isn't set to run on this desktop's Mac Chrome now"
            : reason === "unreachable"
              ? "the server couldn't be asked just now"
              : reason === "late"
                ? "the server didn't answer in time"
                : `the server didn't allow it (${reason})`;
  return `Ran in the desktop's embedded browser, not the session owner's Mac Chrome: ${why}.`;
}

/**
 * Tell the server this device won't run an action bound to it (the user said no, or
 * Chrome can't run here), so its head start for the Mac claim ends and an embedded
 * claim wins at once. Best-effort: without it the embedded claim waits out the head start.
 */
// A promotion gets the action's time but this, so a refused one still has time to run
// embedded, or to say it expired.
const PROMOTION_FALLBACK_RESERVE_MS = 5_000;
// Promotion refusals that mean this window's lease is gone, so the action can't run at all.
const MAC_CHROME_LEASE_LOST = new Set(["expired", "wrong_token"]);

/** What the agent hears when the user hasn't answered the consent dialog before its time is up. */
export const MAC_CHROME_CONSENT_PENDING_ERROR =
  "waiting for you to allow this session's agent to use your Mac's Chrome: answer the dialog in the Omnigent desktop app, then try again";
// Before the server answers the agent with its own timeout, a consent still unanswered is said so.
const CONSENT_ANSWER_MARGIN_MS = 2_000;

/** What `promise` comes to, or "pending" when it hasn't by `by`. */
async function answerBy<T>(promise: Promise<T>, by: number): Promise<T | "pending"> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  const late = new Promise<"pending">((resolve) => {
    timer = setTimeout(() => resolve("pending"), Math.max(0, by - Date.now()));
  });
  try {
    return await Promise.race([promise, late]);
  } finally {
    clearTimeout(timer);
  }
}

async function declineMacChromeClaim(
  conversationId: string,
  actionId: string,
  deviceId: string,
): Promise<void> {
  try {
    await authenticatedFetch(
      `/v1/sessions/${encodeURIComponent(conversationId)}/browser/action_claim/${encodeURIComponent(actionId)}`,
      {
        method: "POST",
        // The head start ends on its own moments later; a retry would arrive after it.
        retryRateLimited: false,
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ executor: "mac_chrome", device_id: deviceId, decline: true }),
      },
    );
  } catch (e) {
    console.warn("[browser-relay] decline failed", e);
  }
}

/** POST the action result WITH the claim token so the server can resolve the
 *  parked Future (and reject any tokenless / mismatched attempt). Best-effort:
 *  a network blip here surfaces to the agent as the server's action timeout. */
async function postResult(
  conversationId: string,
  actionId: string,
  claimToken: string,
  result: ActionResult,
): Promise<void> {
  try {
    await authenticatedFetch(
      `/v1/sessions/${encodeURIComponent(conversationId)}/browser/action_result/${encodeURIComponent(actionId)}`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ result, claim_token: claimToken }),
      },
    );
  } catch (e) {
    // Backend blip — the server's action timeout surfaces it to the agent; log for maintainers.
    console.warn("[browser-relay] POST result failed", e);
  }
}

/**
 * Register the embedded-browser relay. No-op outside Electron. Mounted for the
 * active conversation (from `AppShell`), but it serves EVERY conversation's
 * actions: an action is claimed, dispatched, and answered against the session
 * whose stream delivered it (`sourceConversationId`), not the mounted one — a
 * background conversation can issue a browser action while another is on screen,
 * and its WebContentsView is keyed by that session. Claiming at the mounted
 * (visible) session would be rejected by the server as an owner mismatch.
 *
 * @param conversationId Gate only — the relay registers while a conversation is
 *   open. Routing uses the delivering conversation, not this.
 */
export function useBrowserAgentRelay(conversationId: string | null | undefined): void {
  const relayEnabled = !!conversationId;
  const queryClient = useQueryClient();
  useEffect(() => {
    if (!relayEnabled) return;
    if (!supportsBrowser()) return;
    void loadRelayActions().catch(() => {}); // Retried, and reported, per action.

    let cancelled = false;
    const handler = async (evt: BrowserActionRequestEvent, sourceConversationId: string | null) => {
      if (!sourceConversationId) return; // no delivering session — nothing to target
      const desktop = getBrowserDesktop();
      if (!desktop) return; // no browser-capable shell — nothing to claim
      // Usually loaded already. Before the deadline: the server's wait starts
      // at the claim, so loading mustn't eat into the action's time.
      const actions = await loadRelayActions().catch(() => null);
      // The server's wait starts when it takes the claim, after this.
      const deadlineAt = agentActionDeadlineBeforeClaim();
      // The session's bound desktop runs it on the Mac's Chrome, once the user allows that.
      const mac = evt.macChromeEligible ? macChromeBridge() : null;
      const deviceId = mac ? await macChromeDeviceId().catch(() => null) : null;
      const boundHere = mac !== null && deviceId !== null && evt.boundDevice === deviceId;
      // Already known not to run here (a saved "Don't Allow", no Chrome): decline, run embedded.
      let declined = false;
      // Why the server refused this desktop's Mac claim, if it did: the agent hears it.
      let macRefusal: string | null = null;
      // The Mac claim, if this desktop won it, and whether the Mac's Chrome runs the action.
      let macToken: string | null = null;
      let runsOnMac = false;
      /**
       * Whether the Mac's Chrome runs this held action, given the user's answer and then
       * whatever else it needs (`prepare`): `null` when the agent was answered instead (the
       * dialog still open as its time ran out, its time gone, its tools refused), so nothing
       * runs.
       */
      const startsOnMac = async (
        answered: Promise<boolean>,
        post: (result: ActionResult) => Promise<void>,
        prepare?: () => Promise<boolean>,
      ): Promise<boolean | null> => {
        // A dialog still open as the agent's time runs out is said so, not a bare timeout:
        // only the answer itself, so work after an Allow is never reported as a dialog.
        const answer = await answerBy(
          answered.catch(() => false),
          deadlineAt - CONSENT_ANSWER_MARGIN_MS,
        );
        if (answer === "pending") {
          await post({ ok: false, error: MAC_CHROME_CONSENT_PENDING_ERROR });
          return null;
        }
        if (!answer || cancelled) return false;
        if (prepare && !(await prepare())) return false;
        if (cancelled) return false;
        // The answer may have come after the agent was told this timed out: then it doesn't run.
        if (Date.now() >= deadlineAt) {
          await post({ ok: false, error: AGENT_ACTION_EXPIRED_ERROR });
          return null;
        }
        // The window's advanced-tools switch and the session's tools gate it, as they do embedded.
        const refused =
          actions === null
            ? RELAY_LOAD_ERROR
            : await actions.macChromeToolsError(
                sourceConversationId,
                evt.action,
                evt.args,
                deadlineAt,
              );
        if (refused) {
          await post({ ok: false, error: refused });
          return null;
        }
        return true;
      };
      if (mac && deviceId && boundHere) {
        const saved = await mac.consent(sourceConversationId, "get").catch(() => null);
        declined =
          saved === false ||
          (mac.available !== undefined && !(await mac.available().catch(() => ({ ok: false }))).ok);
        if (declined) await declineMacChromeClaim(sourceConversationId, evt.actionId, deviceId);
      }
      if (mac && deviceId && boundHere && !declined) {
        const claimed = await claimAction(
          sourceConversationId,
          evt.actionId,
          { executor: "mac_chrome", device_id: deviceId },
          (reason) => {
            macRefusal = reason;
          },
        );
        if (claimed) {
          macToken = claimed;
          const post = async (result: ActionResult) => {
            emitBrowserActionSettled(evt, sourceConversationId, result);
            await postResult(sourceConversationId, evt.actionId, claimed, result);
          };
          // Stopped from the tab's menu: refused at once, with no dialog, until let again there.
          if (macChromeRevoked(sourceConversationId)) {
            await post({ ok: false, error: MAC_CHROME_REVOKED_ERROR });
            return;
          }
          // Asked once the action is held: the server waits only a moment for a claim.
          const runs = await startsOnMac(
            mac.consent(sourceConversationId, "ask").then((answer) => answer === true),
            post,
          );
          if (runs === null) return;
          if (!runs) noteEmbeddedFallback(sourceConversationId, evt.action);
          runsOnMac = runs;
        }
      }
      // Claim FIRST — only the winner proceeds, so two windows can't double-execute.
      const claimToken = macToken ?? (await claimAction(sourceConversationId, evt.actionId));
      if (!claimToken) return;
      // A session no desktop was bound to when this was issued: its owner is asked before it
      // runs, so on Allow it runs on this Mac's Chrome too. A Mac claim can't take it (it names
      // the binding the action was issued under), so this window takes the embedded lease
      // first, as the server waits only a moment for a claim, binds the session here if it is
      // still unbound, and promotes that same lease just before running it: the server then
      // checks, against the live session, what a Mac claim would have (still on, still the
      // owner's alone, still bound here under this bind). Anything short of that runs it
      // embedded.
      let promotion: { deviceId: string; generation: string } | null = null;
      let revealedOnMac = false;
      let unboundNotice: string | undefined;
      if (
        !macToken &&
        mac &&
        deviceId &&
        evt.boundDevice == null &&
        !macChromeRevoked(sourceConversationId)
      ) {
        const post = async (result: ActionResult) => {
          emitBrowserActionSettled(evt, sourceConversationId, result);
          await postResult(sourceConversationId, evt.actionId, claimToken, result);
        };
        const offer = offerMacChrome(mac, sourceConversationId, deviceId);
        // After an Allow, the bind has the rest of the action's time; one that lands later
        // still binds the session for its next action.
        const bound = async () => {
          // Boxed, as a generation is a string too.
          const bind = await answerBy(
            offer.binding.catch(() => null).then((generation) => ({ generation })),
            deadlineAt - CONSENT_ANSWER_MARGIN_MS,
          );
          if (bind !== "pending" && bind.generation !== null) {
            promotion = { deviceId, generation: bind.generation };
            return true;
          }
          unboundNotice = `Ran in the desktop's embedded browser, not this Mac's Chrome: ${
            bind === "pending"
              ? "binding the session to this Mac took too long"
              : "the session couldn't be bound to this Mac"
          }.`;
          return false;
        };
        // The checks before any dialog have their own time: only a dialog shown is "waiting".
        const known = await answerBy(offer.preflight, deadlineAt - CONSENT_ANSWER_MARGIN_MS);
        if (known === "pending") {
          unboundNotice =
            "Ran in the desktop's embedded browser, not this Mac's Chrome: checking whether it may run there took too long.";
        } else {
          const runs = await startsOnMac(offer.answer, post, bound);
          if (runs === null) return;
          runsOnMac = runs;
        }
      }
      // Routed, but run embedded here: declined, the Mac claim refused, or another desktop's.
      if (!runsOnMac && !macToken && routedByRelay(evt))
        noteEmbeddedFallback(sourceConversationId, evt.action);
      let notice = macRefusal ? macChromeRefusalNotice(macRefusal) : unboundNotice;
      // browser_tabs can open a URL, so it establishes provenance too.
      const navigates = navigatesAgentBrowser(evt.action);
      // Every action but a navigation reads or drives the page already open.
      const needsHostRevalidation = evt.action !== "navigate";
      let privilegedView = true;
      if (needsHostRevalidation && desktop.browserHasView) {
        try {
          const view = await desktop.browserHasView(sourceConversationId);
          privilegedView =
            view.hostIsThisMachine === true ||
            view.sshPreviewHost === true ||
            view.trustedRemotePreviewHost === true;
        } catch {
          // A failed probe requires current host metadata before acting.
        }
      }
      const revalidateHost = needsHostRevalidation && privilegedView;
      const sourceHostId =
        navigates || revalidateHost
          ? await fetchSessionHostId(sourceConversationId, { queryClient })
          : null;
      const readHostOptions = revalidateHost
        ? {
            sessionHostProtocol: SESSION_HOST_PROTOCOL,
            sshPreviewProtocol: SSH_PREVIEW_PROTOCOL,
            trustedRemotePreviewProtocol: TRUSTED_REMOTE_PREVIEW_PROTOCOL,
            sourceHostId,
          }
        : undefined;
      const rememberedArcaHostId = evt.action === "navigate" ? readArcaHostId() : null;
      const sourceIsArcaHost =
        navigates && sourceHostId !== null
          ? queryClient
              .getQueriesData<Host[]>({ queryKey: ["hosts"] })
              .flatMap(([, rows]) => rows ?? [])
              .some(
                (host) => host.host_id === sourceHostId && isArcaHost(host, rememberedArcaHostId),
              )
          : false;
      // The agent browser tools act on the session's current agent tab, within the deadline.
      const agentDispatch = (
        ...[id, action, args, bridge, ...rest]: Parameters<typeof dispatch>
      ) => {
        const [hostId, rememberedHostId, sourceIsManagedHost, hostOptions] = rest;
        return actions === null
          ? Promise.resolve({ ok: false, error: RELAY_LOAD_ERROR })
          : actions.dispatchAgentBrowserAction(
              dispatch,
              id,
              action,
              args,
              bridge,
              hostId,
              rememberedHostId,
              sourceIsManagedHost,
              { deadlineAt, readHostOptions: hostOptions },
            );
      };
      // On the Mac's Chrome when it was claimed for it. If Chrome can't run it (not installed,
      // failing to start…), the embedded browser does, with the same claim, and the agent is
      // told why.
      const routedDispatch = async (
        ...call: Parameters<typeof dispatch>
      ): Promise<ActionResult> => {
        if (!mac || !runsOnMac) return agentDispatch(...call);
        const [id, action, args, , hostId, rememberedHostId, sourceIsManagedHost] = call;
        // A desktop that decides localhost by the session's host gets it, as before.
        const legacyHost =
          mac.loopbackAnyHost === true
            ? null
            : {
                sourceHostId: hostId ?? (await fetchSessionHostId(id, { queryClient })),
                rememberedHostId,
                sourceIsManagedHost,
              };
        // As embedded: nothing runs once the relay's context is gone.
        if (cancelled) return { ok: false, error: "browser relay context changed" };
        // Turned off while the session's host was looked up: an advanced action doesn't run.
        const offSince = actions?.macChromeToolsOffError(action, args) ?? null;
        if (offSince) return { ok: false, error: offSince };
        // Last before it runs, after everything else it waited on: the server's say on a lease
        // this window took embedded. Asked once, leaving time to run it embedded instead; a
        // refusal does, saying why.
        if (promotion !== null) {
          const { deviceId: device, generation } = promotion;
          promotion = null;
          const by = deadlineAt - PROMOTION_FALLBACK_RESERVE_MS;
          const answer =
            Date.now() >= by
              ? "pending"
              : await answerBy(
                  promoteToMacChrome(id, evt.actionId, {
                    claimToken,
                    deviceId: device,
                    generation,
                  }).then((refused) => ({ refused })),
                  by,
                );
          const refused = answer === "pending" ? "late" : answer.refused;
          // Anything may have changed while the server was asked.
          if (cancelled) return { ok: false, error: "browser relay context changed" };
          if (refused !== null) {
            // The lease is gone (the action ended, or another holds it): nothing may run.
            if (MAC_CHROME_LEASE_LOST.has(refused)) {
              return { ok: false, error: AGENT_ACTION_EXPIRED_ERROR };
            }
            runsOnMac = false;
            noteEmbeddedFallback(sourceConversationId, evt.action);
            notice = macChromeRefusalNotice(refused);
            return agentDispatch(...call);
          }
          if (Date.now() >= deadlineAt) return { ok: false, error: AGENT_ACTION_EXPIRED_ERROR };
          const offNow = actions?.macChromeToolsOffError(action, args) ?? null;
          if (offNow) return { ok: false, error: offNow };
        }
        // Shown once it runs there, not before: until now it could still run embedded.
        if (!revealedOnMac) {
          revealedOnMac = true;
          notifyMacChromeAction(sourceConversationId, evt.action);
        }
        const { result, unavailable } = await runOnMacChrome(mac, id, action, args, {
          actionId: evt.actionId,
          claimToken,
          deadlineAt,
          legacyHost,
        });
        if (!unavailable) return result;
        runsOnMac = false;
        noteEmbeddedFallback(sourceConversationId, evt.action);
        notice = `Ran in the desktop's embedded browser, not this session's Mac Chrome: ${result.error ?? "it is unavailable"}`;
        return agentDispatch(...call);
      };
      let result = cancelled
        ? { ok: false, error: "browser relay context changed" }
        : await routedDispatch(
            sourceConversationId,
            evt.action,
            evt.args,
            desktop,
            sourceHostId,
            rememberedArcaHostId,
            sourceIsArcaHost,
            readHostOptions,
          );
      if (
        !cancelled &&
        needsHostRevalidation &&
        !readHostOptions &&
        !result.ok &&
        result.error === "Current session host is required to read this browser view"
      ) {
        // A view can become host-local after the probe; retry once with fresh provenance.
        const currentHostId = await fetchSessionHostId(sourceConversationId, { queryClient });
        result = cancelled
          ? { ok: false, error: "browser relay context changed" }
          : await routedDispatch(
              sourceConversationId,
              evt.action,
              evt.args,
              desktop,
              currentHostId,
              rememberedArcaHostId,
              sourceIsArcaHost,
              {
                sessionHostProtocol: SESSION_HOST_PROTOCOL,
                sshPreviewProtocol: SSH_PREVIEW_PROTOCOL,
                trustedRemotePreviewProtocol: TRUSTED_REMOTE_PREVIEW_PROTOCOL,
                sourceHostId: currentHostId,
              },
            );
      }
      const posted: ActionResult = notice ? { ...result, notice } : result;
      emitBrowserActionSettled(evt, sourceConversationId, posted);
      await postResult(sourceConversationId, evt.actionId, claimToken, posted);
    };

    const unsubscribe = onBrowserActionRequest(handler);
    return () => {
      cancelled = true;
      unsubscribe();
    };
  }, [relayEnabled, queryClient]);
}
