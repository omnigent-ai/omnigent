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
  macChromeBridge,
  type MacChromeBridge,
} from "@/components/ChromeBrowserPane/macChromeLocalSocket";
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
import { authenticatedFetch } from "@/lib/identity";
import { useQueryClient } from "@tanstack/react-query";
import { loadOnce } from "@/lib/loadOnce";
import { isArcaHost, readArcaHostId, writeArcaHostId } from "@/lib/arcaHost";
import { navigatesAgentBrowser } from "@/components/BrowserPane/agentTools/actionKinds";
import { agentActionDeadlineBeforeClaim } from "@/components/BrowserPane/agentTools/deadline";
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

/** POC: run a claimed action on the session's Mac Chrome tab, with the relay's own result shaping. */
async function runOnMacChrome(
  mac: MacChromeBridge,
  sessionId: string,
  action: string,
  args: Record<string, unknown>,
  deadlineAt: number,
): Promise<ActionResult> {
  try {
    const perform = (name: string, params?: Record<string, unknown>) =>
      mac.agent({ sessionId, op: "perform", action: name, params: params ?? {}, deadlineAt });
    // The few desktop primitives `dispatch` calls, pointed at the Mac's Chrome.
    const macDesktop = {
      browserOpenOrNavigate: (_id: string, url: string) =>
        mac.agent({ sessionId, op: "navigate", url, deadlineAt }),
      browserScreenshot: () => mac.agent({ sessionId, op: "screenshot", deadlineAt }),
      browserPerformAction: (_id: string, name: string, params?: Record<string, unknown>) =>
        perform(name, params),
    } as unknown as BrowserDesktopBridge;
    const { provenance: _fromModel, ...modelArgs } = args;
    // Real input, as host Chrome gives: the Mac's Chrome takes trusted CDP input.
    const provenance = { sourceHostId: null, realInput: action === "type" };
    if (MAC_CHROME_CORE_ACTIONS.has(action)) {
      const sent = action === "click" || action === "type" ? { ...modelArgs, provenance } : args;
      return await dispatch(sessionId, action, sent, macDesktop, null, null, false);
    }
    if (action === "tabs")
      return { ok: false, error: "browser_tabs isn't supported on the Mac's Chrome yet" };
    const r = await perform(action, { ...modelArgs, provenance });
    if (!r?.ok) return { ok: false, error: r?.error ?? `${action} failed` };
    try {
      const data = r.result ? (JSON.parse(r.result) as Record<string, unknown>) : null;
      return data && typeof data === "object" ? { ok: true, data } : { ok: true };
    } catch {
      return { ok: true };
    }
  } catch (e) {
    return { ok: false, error: (e as Error).message };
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
): Promise<string | null> {
  try {
    const resp = await authenticatedFetch(
      `/v1/sessions/${encodeURIComponent(conversationId)}/browser/action_claim/${encodeURIComponent(actionId)}`,
      executor
        ? {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(executor),
          }
        : { method: "POST" },
    );
    if (!resp.ok) return null;
    const body = (await resp.json()) as { claimed?: boolean; claim_token?: string };
    if (body?.claimed && typeof body.claim_token === "string") return body.claim_token;
    return null;
  } catch (e) {
    console.warn("[browser-relay] claim failed", e);
    return null;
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
      // POC: the session's bound, consented desktop runs it on the Mac's Chrome; any
      // refusal falls through to the embedded claim below.
      const mac = macChromeBridge();
      if (mac && evt.macChromeEligible && evt.boundDevice) {
        const deviceId = await mac.deviceId().catch(() => null);
        const consented =
          deviceId === evt.boundDevice &&
          (await mac.consent(sourceConversationId, { ask: false }).catch(() => false));
        if (deviceId && consented) {
          const claimStartedAt = performance.now();
          const macToken = await claimAction(sourceConversationId, evt.actionId, {
            executor: "mac_chrome",
            device_id: deviceId,
          });
          const claimedAt = performance.now();
          if (macToken) {
            const macResult = await runOnMacChrome(
              mac,
              sourceConversationId,
              evt.action,
              evt.args,
              deadlineAt,
            );
            const ranAt = performance.now();
            emitBrowserActionSettled(evt, sourceConversationId, macResult);
            await postResult(sourceConversationId, evt.actionId, macToken, macResult);
            // POC: where an action's time goes on the desktop.
            console.info(
              `[mac-chrome] ${evt.action} ok=${macResult.ok} claim ${Math.round(claimedAt - claimStartedAt)} ms, run ${Math.round(ranAt - claimedAt)} ms, result ${Math.round(performance.now() - ranAt)} ms`,
            );
            return;
          }
        }
      }
      // Claim FIRST — only the winner proceeds, so two windows can't double-execute.
      const claimToken = await claimAction(sourceConversationId, evt.actionId);
      if (!claimToken) return;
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
      let result = cancelled
        ? { ok: false, error: "browser relay context changed" }
        : await agentDispatch(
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
          : await agentDispatch(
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
      emitBrowserActionSettled(evt, sourceConversationId, result);
      await postResult(sourceConversationId, evt.actionId, claimToken, result);
    };

    const unsubscribe = onBrowserActionRequest(handler);
    return () => {
      cancelled = true;
      unsubscribe();
    };
  }, [relayEnabled, queryClient]);
}
