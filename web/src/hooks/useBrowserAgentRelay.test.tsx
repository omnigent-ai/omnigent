import { renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import type * as NativeBridge from "@/lib/nativeBridge";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// supportsBrowser gates the whole relay; force it true so the hook registers.
vi.mock("@/lib/nativeBridge", async (importOriginal) => ({
  ...(await importOriginal<typeof NativeBridge>()),
  isElectronShell: () => true,
  supportsBrowser: () => true,
}));

// The relay POSTs claim + result through authenticatedFetch; mock it so we can
// script the claim response and inspect the result POST body.
const authenticatedFetch = vi.fn();
vi.mock("@/lib/identity", () => ({
  authenticatedFetch: (...args: unknown[]) => authenticatedFetch(...args),
  getCurrentUserId: () => "ada@example.com",
}));
const getSessionSlim = vi.fn();
vi.mock("@/lib/sessionsApi", () => ({
  getSessionSlim: (...args: unknown[]) => getSessionSlim(...args),
}));
import { setSessionHost, setSessionParent } from "@/lib/sessionHost";
import { readArcaHostId, writeArcaHostId } from "@/lib/arcaHost";

import { emitBrowserActionRequest, onBrowserActionSettled } from "@/lib/browserActionBus";
import type { BrowserActionRequestEvent } from "@/lib/events";
import { MAC_CHROME_CONSENT_PENDING_ERROR, useBrowserAgentRelay } from "./useBrowserAgentRelay";
import {
  MAC_CHROME_REVOKED_ERROR,
  noteMacChromeRevoked,
  onEmbeddedFallback,
  onMacChromeAction,
} from "@/lib/macChrome";
import { AGENT_ACTION_EXPIRED_ERROR } from "@/components/BrowserPane/agentTools/deadline";
import { writeBrowserAgentToolsEnabled } from "@/components/BrowserPane/agentTools/preferences";
import { fetchSessionHostId } from "@/lib/fetchSessionHostId";
import legacyActions from "../../electron/test/fixtures/browserActions-v0.18.json";

const CONV = "conv_relay";
const renderRelay = (visibleId: string | null | undefined = CONV, client = new QueryClient()) => {
  return renderHook(({ id }) => useBrowserAgentRelay(id), {
    initialProps: { id: visibleId },
    wrapper: ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    ),
  });
};

/** Build a `browser.action_request` event for the bus. */
function actionEvent(
  action: string,
  args: Record<string, unknown> = {},
  actionId = "baction_1",
): BrowserActionRequestEvent {
  return { type: "browser_action_request", actionId, action, args };
}

/** A Response-like stub for authenticatedFetch. */
function jsonResponse(body: unknown, ok = true): Response {
  return {
    ok,
    json: () => Promise.resolve(body),
  } as unknown as Response;
}

/** Install a `window.omnigentDesktop` bridge; returns the mock so tests assert
 *  on the exact calls / scripted JS. */
function installBridge(overrides: Record<string, unknown> = {}) {
  const bridge = {
    browserOpenOrNavigate: vi.fn().mockResolvedValue({ ok: true, created: true }),
    browserHasView: vi.fn().mockResolvedValue({ exists: true, hostIsThisMachine: false }),
    browserScreenshot: vi
      .fn()
      .mockResolvedValue({ ok: true, dataUrl: "data:image/png;base64,AAA" }),
    browserPerformAction: vi.fn().mockResolvedValue({ ok: true, result: "ok" }),
    ...overrides,
  };
  (window as unknown as { omnigentDesktop?: unknown }).omnigentDesktop = bridge;
  return bridge;
}

/** Mount the relay and dispatch one action through the bus, then wait for the
 *  full claim → dispatch → result chain to settle. When the claim is expected
 *  to win, wait for the result POST; otherwise (drop paths) just wait for the
 *  single claim fetch to have fired. */
async function runAction(
  evt: BrowserActionRequestEvent,
  opts: { client?: QueryClient; expectResult?: boolean; source?: string } = {},
): Promise<void> {
  const { client = new QueryClient(), expectResult = true, source = CONV } = opts;
  renderRelay(CONV, client);
  emitBrowserActionRequest(evt, source);
  if (expectResult) {
    await vi.waitFor(() => {
      expect(
        authenticatedFetch.mock.calls.some((c) => String(c[0]).includes("/browser/action_result/")),
      ).toBe(true);
    });
  } else {
    await vi.waitFor(() => expect(authenticatedFetch).toHaveBeenCalled());
    // Give the (dropped) handler a couple of turns to prove it does nothing more.
    await Promise.resolve();
    await Promise.resolve();
  }
}

/** The claim_token the winning-claim response carries in most tests. */
const WON = jsonResponse({ claimed: true, claim_token: "tok_1" });

/** Read the result body POSTed back for the last action_result call. */
function postedResult(): Record<string, unknown> {
  const call = authenticatedFetch.mock.calls.find((c) =>
    String(c[0]).includes("/browser/action_result/"),
  );
  if (!call) throw new Error("no action_result POST recorded");
  return JSON.parse((call[1] as { body: string }).body) as Record<string, unknown>;
}

beforeEach(() => {
  writeArcaHostId(null);
  authenticatedFetch.mockReset();
  getSessionSlim.mockReset().mockImplementation(async (id: string) => ({
    id,
    hostId: null,
    parentSessionId: null,
  }));
  for (const id of [CONV, "conv_visible_B", "conv_background_A", "parent", "middle", "root"]) {
    setSessionHost(id, null);
    setSessionParent(id, null);
  }
});

afterEach(() => {
  vi.clearAllMocks();
  (window as unknown as { omnigentDesktop?: unknown }).omnigentDesktop = undefined;
});

describe("useBrowserAgentRelay — claim-first protocol", () => {
  it("drops the action when the claim is lost (no dispatch, no result POST)", async () => {
    const bridge = installBridge();
    authenticatedFetch.mockResolvedValueOnce(jsonResponse({ claimed: false }));

    await runAction(actionEvent("navigate", { url: "https://example.com" }), {
      expectResult: false,
    });

    // Only the claim fetch fired; no dispatch, no result POST.
    expect(bridge.browserOpenOrNavigate).not.toHaveBeenCalled();
    expect(
      authenticatedFetch.mock.calls.some((c) => String(c[0]).includes("/browser/action_result/")),
    ).toBe(false);
  });

  it("drops the action when the claim call is not ok", async () => {
    const bridge = installBridge();
    authenticatedFetch.mockResolvedValueOnce(jsonResponse({}, false));

    await runAction(actionEvent("screenshot"), { expectResult: false });

    expect(bridge.browserScreenshot).not.toHaveBeenCalled();
  });

  it("drops the action when the claim fetch throws", async () => {
    const bridge = installBridge();
    authenticatedFetch.mockRejectedValueOnce(new Error("network"));

    await runAction(actionEvent("screenshot"), { expectResult: false });

    expect(bridge.browserScreenshot).not.toHaveBeenCalled();
  });

  it("on a won claim, dispatches and POSTs the result with the claim token", async () => {
    const bridge = installBridge();
    authenticatedFetch.mockResolvedValueOnce(WON).mockResolvedValueOnce(jsonResponse({}));

    await runAction(actionEvent("navigate", { url: "https://example.com" }));

    expect(bridge.browserOpenOrNavigate).toHaveBeenCalledWith(
      CONV,
      "https://example.com",
      undefined,
      {
        force: true,
        agent: true,
      },
    );
    const body = postedResult();
    expect(body.claim_token).toBe("tok_1");
    expect((body.result as { ok: boolean }).ok).toBe(true);
  });

  it("tells this window how an action it ran ended, with the result it posts", async () => {
    installBridge();
    authenticatedFetch.mockResolvedValueOnce(WON).mockResolvedValueOnce(jsonResponse({}));
    const settled = vi.fn();
    const stop = onBrowserActionSettled(settled);
    const event = actionEvent("navigate", { url: "https://example.com" });

    await runAction(event);
    stop();

    expect(settled).toHaveBeenCalledOnce();
    expect(settled).toHaveBeenCalledWith(event, CONV, postedResult().result);
  });

  it("keeps the consent continuation token when a newer navigation finishes during host refresh", async () => {
    let resolveFresh!: (session: unknown) => void;
    const fresh = new Promise((resolve) => {
      resolveFresh = resolve;
    });
    const session = { id: CONV, hostId: "host-a", parentSessionId: null };
    getSessionSlim.mockResolvedValueOnce(session).mockReturnValue(fresh);
    authenticatedFetch.mockResolvedValueOnce(WON).mockResolvedValue(jsonResponse({}));
    let first = true;
    let currentToken = "consent-a";
    let loaded = "";
    const bridge = installBridge({
      browserOpenOrNavigate: vi.fn(
        async (
          _viewId: string,
          url: string,
          _bounds?: unknown,
          opts?: NativeBridge.BrowserHostOptions,
        ) => {
          if (first) {
            first = false;
            return { ok: false, retryWithFreshHost: true, navigationRetryToken: currentToken };
          }
          if (opts?.navigationRetryToken && opts.navigationRetryToken !== currentToken) {
            return { ok: false, error: "navigation superseded or closed" };
          }
          currentToken = "newer";
          loaded = url;
          return { ok: true };
        },
      ),
    });
    const pending = runAction(actionEvent("navigate", { url: "http://localhost:5173" }));
    await vi.waitFor(() => expect(getSessionSlim).toHaveBeenCalledTimes(2));
    await bridge.browserOpenOrNavigate(CONV, "https://example.com/newer", undefined, {});
    resolveFresh(session);
    await pending;
    expect(bridge.browserOpenOrNavigate).toHaveBeenLastCalledWith(
      CONV,
      "http://localhost:5173",
      undefined,
      expect.objectContaining({ navigationRetryToken: "consent-a" }),
    );
    expect(postedResult().result).toEqual({ ok: false, error: "navigation superseded or closed" });
    expect(loaded).toBe("https://example.com/newer");
  });

  it("tells this window when an action it ran failed, with the error it posts", async () => {
    installBridge({
      browserOpenOrNavigate: vi.fn().mockResolvedValue({ ok: false, error: "blocked host" }),
    });
    authenticatedFetch.mockResolvedValueOnce(WON).mockResolvedValueOnce(jsonResponse({}));
    const settled = vi.fn();
    const stop = onBrowserActionSettled(settled);
    const event = actionEvent("navigate", { url: "https://example.com" });

    await runAction(event);
    stop();

    const posted = postedResult().result as { ok: boolean; error?: string };
    expect(posted).toMatchObject({ ok: false });
    expect(settled).toHaveBeenCalledOnce();
    expect(settled).toHaveBeenCalledWith(event, CONV, posted);
  });

  it("says nothing of an action another window claimed", async () => {
    installBridge();
    authenticatedFetch.mockResolvedValueOnce(jsonResponse({ claimed: false }));
    const settled = vi.fn();
    const stop = onBrowserActionSettled(settled);

    await runAction(actionEvent("screenshot"), { expectResult: false });
    stop();

    expect(settled).not.toHaveBeenCalled();
  });

  it("routes claim, dispatch, and result to the delivering conversation, not the mounted one", async () => {
    // A background conversation (A) issues a browser action while a different
    // conversation (B) is on screen and owns the relay. Every hop must target A:
    // claiming at B is rejected as an owner mismatch, so nothing executes and
    // A's browser tool times out. This is what background streams made reachable.
    const VISIBLE = "conv_visible_B";
    const BACKGROUND = "conv_background_A";
    const bridge = installBridge();
    authenticatedFetch.mockResolvedValueOnce(WON).mockResolvedValueOnce(jsonResponse({}));

    renderRelay(VISIBLE);
    emitBrowserActionRequest(actionEvent("navigate", { url: "https://a" }), BACKGROUND);

    await vi.waitFor(() => {
      expect(
        authenticatedFetch.mock.calls.some((c) => String(c[0]).includes("/browser/action_result/")),
      ).toBe(true);
    });

    const claimUrl = String(
      authenticatedFetch.mock.calls.find((c) =>
        String(c[0]).includes("/browser/action_claim/"),
      )![0],
    );
    expect(claimUrl).toContain(`/v1/sessions/${BACKGROUND}/browser/action_claim/`);
    expect(claimUrl).not.toContain(VISIBLE);

    // Dispatch targeted A's WebContentsView, and the result posted to A.
    expect(bridge.browserOpenOrNavigate).toHaveBeenCalledWith(BACKGROUND, "https://a", undefined, {
      force: true,
      agent: true,
    });
    const resultUrl = String(
      authenticatedFetch.mock.calls.find((c) =>
        String(c[0]).includes("/browser/action_result/"),
      )![0],
    );
    expect(resultUrl).toContain(`/v1/sessions/${BACKGROUND}/browser/action_result/`);
  });

  it("completes the source session's screenshot when the visible session changes mid-claim", async () => {
    const bridge = installBridge();
    let resolveClaim!: (response: Response) => void;
    authenticatedFetch
      .mockImplementationOnce(
        () =>
          new Promise<Response>((resolve) => {
            resolveClaim = resolve;
          }),
      )
      .mockResolvedValue(jsonResponse({}));
    const hook = renderRelay(CONV);
    emitBrowserActionRequest(actionEvent("screenshot"), "conv_background_A");
    await vi.waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
    hook.rerender({ id: "conv_visible_B" });
    resolveClaim(WON);
    await vi.waitFor(() =>
      expect(postedResult().result).toEqual({
        ok: true,
        data_url: "data:image/png;base64,AAA",
      }),
    );
    expect(bridge.browserScreenshot).toHaveBeenCalledWith("conv_background_A");
    expect(authenticatedFetch.mock.calls[0][0]).toContain(
      "/v1/sessions/conv_background_A/browser/action_claim/",
    );
    expect(authenticatedFetch.mock.calls[1][0]).toContain(
      "/v1/sessions/conv_background_A/browser/action_result/",
    );
  });

  it("cancels a pending claimed action when leaving all conversations", async () => {
    const bridge = installBridge();
    let resolveClaim!: (response: Response) => void;
    authenticatedFetch
      .mockImplementationOnce(
        () =>
          new Promise<Response>((resolve) => {
            resolveClaim = resolve;
          }),
      )
      .mockResolvedValue(jsonResponse({}));
    const hook = renderRelay();
    emitBrowserActionRequest(actionEvent("screenshot"), "conv_background_A");
    await vi.waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
    hook.rerender({ id: null });
    resolveClaim(WON);
    await vi.waitFor(() =>
      expect(postedResult().result).toEqual({
        ok: false,
        error: "browser relay context changed",
      }),
    );
    expect(bridge.browserScreenshot).not.toHaveBeenCalled();
    emitBrowserActionRequest(actionEvent("screenshot", {}, "later"), "conv_background_A");
    expect(authenticatedFetch).toHaveBeenCalledTimes(2);
  });
});

describe("useBrowserAgentRelay — action dispatch", () => {
  beforeEach(() => {
    // Every dispatch test wins the claim, then a benign result POST.
    authenticatedFetch.mockResolvedValue(WON);
  });
  it("derives inherited provenance from the source session, never model args or visible host", async () => {
    const bridge = installBridge();
    writeArcaHostId("arca-host");
    setSessionHost(CONV, "local-host");
    setSessionHost("parent", "arca-host");
    setSessionParent("conv_background_A", "parent");
    getSessionSlim.mockImplementation(async (id: string) => ({
      id,
      hostId: id === "parent" ? "arca-host" : null,
      parentSessionId: id === "parent" ? null : "parent",
    }));
    await runAction(
      actionEvent("navigate", {
        url: "http://localhost:5173",
        sourceHostId: "forged",
        sessionHostProtocol: 1,
        isArca: true,
      }),
      { source: "conv_background_A" },
    );
    expect(bridge.browserOpenOrNavigate).toHaveBeenCalledWith(
      "conv_background_A",
      "http://localhost:5173",
      undefined,
      {
        force: true,
        agent: true,
        sourceHostId: "arca-host",
        sessionHostProtocol: 1,
        rememberedArcaHostId: "arca-host",
      },
    );
    expect(getSessionSlim.mock.calls.map(([id]) => id)).toEqual(["conv_background_A", "parent"]);
  });

  it.each([
    { name: "recovery", response: { ok: true }, remembersHost: true, onMacChrome: false },
    {
      name: "SSH",
      response: { ok: true, sshPreviewHost: true },
      remembersHost: false,
      onMacChrome: false,
    },
    {
      name: "trusted remote",
      response: { ok: true, trustedRemotePreviewHost: true },
      remembersHost: false,
      onMacChrome: false,
    },
    // On Mac Chrome, localhost is the Mac's own: nothing of the session's host is remembered.
    { name: "on Mac Chrome", response: { ok: true }, remembersHost: false, onMacChrome: true },
    // An older desktop's Mac Chrome (no loopbackAnyHost) opens the Mac's localhost as well.
    {
      name: "on an older desktop's Mac Chrome",
      response: { ok: true },
      remembersHost: false,
      onMacChrome: "older",
    },
  ])("isolates preview identity: $name", async ({ response, remembersHost, onMacChrome }) => {
    // The Mac Chrome suite's device: this desktop's id is read once per page.
    const device = "mac-11111111-2222-3333-4444-555555555555";
    const macChrome = {
      version: 1,
      loopbackAnyHost: onMacChrome === "older" ? undefined : true,
      deviceId: vi.fn().mockResolvedValue(device),
      consent: vi.fn().mockResolvedValue(true),
      agent: vi.fn().mockResolvedValue(response),
    };
    const bridge = installBridge({
      browserOpenOrNavigate: vi.fn().mockResolvedValue(response),
      ...(onMacChrome ? { macChrome } : {}),
    });
    const client = new QueryClient();
    client.setQueryData(
      ["hosts", { includeSandbox: false }],
      [
        {
          host_id: "actual-arca-host-b",
          name: "Jackson's arca",
          owner: "jackson",
          status: "online",
        },
      ],
    );
    writeArcaHostId("remembered-host-a");
    setSessionHost("conv_background_A", "actual-arca-host-b");
    getSessionSlim.mockResolvedValue({
      id: "conv_background_A",
      hostId: "actual-arca-host-b",
      parentSessionId: null,
    });

    const storageBefore = { ...localStorage };
    const navigate = actionEvent("navigate", { url: "http://localhost:5173" });
    await runAction(
      onMacChrome ? { ...navigate, macChromeEligible: true, boundDevice: device } : navigate,
      { client, source: "conv_background_A" },
    );
    if (onMacChrome) {
      expect(bridge.browserOpenOrNavigate).not.toHaveBeenCalled();
      expect(macChrome.agent).toHaveBeenCalledWith(
        expect.objectContaining({ op: "navigate", url: "http://localhost:5173" }),
      );
      const [request] = macChrome.agent.mock.calls[0];
      if (onMacChrome === "older") {
        // It gets the session's host, the remembered one included, as before.
        expect(request.hostOptions).toMatchObject({
          sourceHostId: expect.any(String),
          rememberedHostId: "remembered-host-a",
        });
      } else {
        expect(request).not.toHaveProperty("hostOptions");
      }
      expect({ ...localStorage }).toEqual(storageBefore);
      return;
    }

    expect(bridge.browserOpenOrNavigate).toHaveBeenCalledWith(
      "conv_background_A",
      "http://localhost:5173",
      undefined,
      {
        force: true,
        agent: true,
        sourceHostId: "actual-arca-host-b",
        sessionHostProtocol: 1,
        rememberedArcaHostId: "remembered-host-a",
        sourceIsArcaHost: true,
      },
    );
    if (!remembersHost) {
      expect({ ...localStorage }).toEqual(storageBefore);
      return;
    }
    expect(readArcaHostId()).toBe("actual-arca-host-b");
  });

  it("loads a child's own host before granting eligibility from a parent-list hint", async () => {
    const bridge = installBridge();
    setSessionHost("parent", "arca-host");
    setSessionParent("conv_background_A", "parent");
    getSessionSlim.mockResolvedValue({
      id: "conv_background_A",
      hostId: "other-host",
      parentSessionId: "parent",
    });
    await runAction(actionEvent("navigate", { url: "http://localhost:5173" }), {
      source: "conv_background_A",
    });
    expect(bridge.browserOpenOrNavigate).toHaveBeenCalledWith(
      "conv_background_A",
      "http://localhost:5173",
      undefined,
      { force: true, agent: true, sourceHostId: "other-host", sessionHostProtocol: 1 },
    );
  });

  it("uses the current remote host after a move despite another window's cached local host", async () => {
    const bridge = installBridge();
    const client = new QueryClient();
    client.setQueryData(["session", "conv_background_A"], {
      id: "conv_background_A",
      hostId: "local-host",
      parentSessionId: "parent",
    });
    setSessionHost("parent", "arca-host");
    setSessionParent("conv_background_A", "parent");
    getSessionSlim.mockResolvedValue({
      id: "conv_background_A",
      hostId: "remote-host",
      parentSessionId: "parent",
    });
    renderRelay(CONV, client);
    emitBrowserActionRequest(
      actionEvent("navigate", { url: "http://localhost:5173" }),
      "conv_background_A",
    );
    await vi.waitFor(() => expect(postedResult().result).toHaveProperty("ok", true));
    expect(getSessionSlim).toHaveBeenCalledExactlyOnceWith("conv_background_A");
    expect(bridge.browserOpenOrNavigate).toHaveBeenCalledWith(
      "conv_background_A",
      "http://localhost:5173",
      undefined,
      { force: true, agent: true, sourceHostId: "remote-host", sessionHostProtocol: 1 },
    );
  });

  it("reads an unloaded intermediate's own host instead of borrowing a distant Arca hint", async () => {
    const bridge = installBridge();
    setSessionParent(CONV, "middle");
    setSessionParent("middle", "root");
    setSessionHost("root", "arca-host");
    getSessionSlim.mockImplementation(async (id: string) => ({
      id,
      hostId: id === "middle" ? "other-host" : null,
      parentSessionId: id === CONV ? "middle" : "root",
    }));
    await runAction(actionEvent("navigate", { url: "http://localhost:5173" }));
    expect(getSessionSlim.mock.calls.map(([id]) => id)).toEqual([CONV, "middle"]);
    expect(bridge.browserOpenOrNavigate).toHaveBeenCalledWith(
      CONV,
      "http://localhost:5173",
      undefined,
      { force: true, agent: true, sourceHostId: "other-host", sessionHostProtocol: 1 },
    );
  });

  it("revalidates every hostless ancestry hop despite cached ancestor snapshots", async () => {
    const bridge = installBridge();
    const client = new QueryClient();
    client.setQueryData(["session", "middle"], {
      id: "middle",
      hostId: null,
      parentSessionId: "root",
    });
    client.setQueryData(["session", "root"], {
      id: "root",
      hostId: "arca-host",
      parentSessionId: null,
    });
    setSessionParent(CONV, "middle");
    setSessionParent("middle", "root");
    setSessionHost("root", "arca-host");
    getSessionSlim.mockImplementation(async (id: string) => ({
      id,
      hostId: id === "root" ? "arca-host" : null,
      parentSessionId: id === CONV ? "middle" : id === "middle" ? "root" : null,
    }));
    renderRelay(CONV, client);
    emitBrowserActionRequest(actionEvent("navigate", { url: "http://localhost:5173" }), CONV);
    await vi.waitFor(() => expect(postedResult().result).toHaveProperty("ok", true));
    expect(getSessionSlim.mock.calls.map(([id]) => id)).toEqual([CONV, "middle", "root"]);
    expect(bridge.browserOpenOrNavigate).toHaveBeenCalledWith(
      CONV,
      "http://localhost:5173",
      undefined,
      { force: true, agent: true, sourceHostId: "arca-host", sessionHostProtocol: 1 },
    );
  });

  it.each(["lookup failure", "cycle"])(
    "does not borrow a distant host hint when authoritative ancestry ends in %s",
    async (failure) => {
      const bridge = installBridge();
      const client = new QueryClient();
      client.setQueryData(["session", "root"], {
        id: "root",
        hostId: "arca-host",
        parentSessionId: null,
      });
      setSessionParent(CONV, "middle");
      setSessionParent("middle", "root");
      setSessionHost("root", "arca-host");
      getSessionSlim.mockImplementation(async (id: string) => {
        if (id === "middle" && failure === "lookup failure") {
          throw new Error("ancestor unavailable");
        }
        return { id, hostId: null, parentSessionId: id === CONV ? "middle" : CONV };
      });
      renderRelay(CONV, client);
      emitBrowserActionRequest(actionEvent("navigate", { url: "http://localhost:5173" }), CONV);
      await vi.waitFor(() => expect(postedResult().result).toHaveProperty("ok", true));
      expect(getSessionSlim.mock.calls.map(([id]) => id)).toEqual([CONV, "middle"]);
      expect(bridge.browserOpenOrNavigate).toHaveBeenCalledWith(
        CONV,
        "http://localhost:5173",
        undefined,
        { force: true, agent: true },
      );
    },
  );

  it.each(["http://localhost:5173", "https://example.com"])(
    "does not authorize an inherited hint after the source lookup fails (%s)",
    async (url) => {
      const bridge = installBridge();
      setSessionHost("parent", "arca-host");
      setSessionParent("conv_background_A", "parent");
      getSessionSlim.mockRejectedValue(new Error("source unavailable"));
      await runAction(actionEvent("navigate", { url }), { source: "conv_background_A" });
      expect(bridge.browserOpenOrNavigate).toHaveBeenCalledWith(
        "conv_background_A",
        url,
        undefined,
        { force: true, agent: true },
      );
      expect(getSessionSlim.mock.calls.map(([id]) => id)).toEqual(["conv_background_A"]);
    },
  );

  it("fetches missing source metadata and leaves failed/unknown resolution unprivileged", async () => {
    const bridge = installBridge();
    getSessionSlim.mockRejectedValue(new Error("unknown session"));
    await runAction(actionEvent("navigate", { url: "http://localhost:5173", isArca: true }));
    expect(getSessionSlim).toHaveBeenCalledWith(CONV);
    expect(bridge.browserOpenOrNavigate).toHaveBeenCalledWith(
      CONV,
      "http://localhost:5173",
      undefined,
      { force: true, agent: true },
    );
  });

  it.each(["source", "ancestor"])(
    "keeps a pending %s lookup tied to its source across visible-session switches",
    async (pendingHop) => {
      const bridge = installBridge();
      let resolvePending!: (host: unknown) => void;
      const pending = new Promise((resolve) => {
        resolvePending = resolve;
      });
      const sourceId = "conv_background_A";
      const pendingId = pendingHop === "source" ? sourceId : "parent";
      getSessionSlim.mockImplementation((id: string) =>
        id === pendingId
          ? pending
          : Promise.resolve({ id, hostId: null, parentSessionId: "parent" }),
      );
      const hook = renderRelay();
      emitBrowserActionRequest(actionEvent("navigate", { url: "http://localhost:5173" }), sourceId);
      await vi.waitFor(() => expect(getSessionSlim).toHaveBeenCalledWith(pendingId));
      hook.rerender({ id: "conv_visible_B" });
      setSessionHost("conv_visible_B", "local-host");
      resolvePending({ id: pendingId, hostId: "arca-host", parentSessionId: null });
      await vi.waitFor(() =>
        expect(postedResult().result).toEqual({
          ok: true,
          data: { final_url: "http://localhost:5173" },
        }),
      );
      expect(getSessionSlim.mock.calls.map(([id]) => id)).toEqual(
        pendingHop === "source" ? [sourceId] : [sourceId, "parent"],
      );
      expect(bridge.browserOpenOrNavigate).toHaveBeenCalledWith(
        sourceId,
        "http://localhost:5173",
        undefined,
        { force: true, agent: true, sourceHostId: "arca-host", sessionHostProtocol: 1 },
      );
      expect(authenticatedFetch.mock.calls[1][0]).toContain(
        "/v1/sessions/conv_background_A/browser/action_result/",
      );
    },
  );

  it("does not dispatch a stale metadata resolution after relay unmount", async () => {
    const bridge = installBridge();
    let resolve!: (source: unknown) => void;
    getSessionSlim.mockImplementation(
      () =>
        new Promise((r) => {
          resolve = r;
        }),
    );
    const hook = renderRelay();
    emitBrowserActionRequest(actionEvent("navigate", { url: "http://localhost:5173" }), CONV);
    await vi.waitFor(() => expect(getSessionSlim).toHaveBeenCalledWith(CONV));
    hook.unmount();
    resolve({ id: CONV, hostId: "arca-host", parentSessionId: null });
    await vi.waitFor(() =>
      expect(postedResult().result).toEqual({
        ok: false,
        error: "browser relay context changed",
      }),
    );
    expect(bridge.browserOpenOrNavigate).not.toHaveBeenCalled();
  });

  it("navigate: reports the final_url and marks it agent+force", async () => {
    installBridge();
    await runAction(actionEvent("navigate", { url: "https://myhost/page" }));
    expect((postedResult().result as { data: { final_url: string } }).data.final_url).toBe(
      "https://myhost/page",
    );
  });

  it("navigate: empty url is rejected before touching the bridge", async () => {
    const bridge = installBridge();
    await runAction(actionEvent("navigate", { url: "" }));
    expect(bridge.browserOpenOrNavigate).not.toHaveBeenCalled();
    expect((postedResult().result as { ok: boolean; error: string }).error).toMatch(
      /url is required/,
    );
  });

  it("navigate: surfaces the bridge error when the registry rejects", async () => {
    installBridge({
      browserOpenOrNavigate: vi.fn().mockResolvedValue({ ok: false, error: "blocked host" }),
    });
    await runAction(actionEvent("navigate", { url: "https://x" }));
    expect((postedResult().result as { error: string }).error).toBe("blocked host");
  });

  it("screenshot: returns the data_url from the bridge", async () => {
    installBridge();
    await runAction(actionEvent("screenshot"));
    expect((postedResult().result as { data_url: string }).data_url).toBe(
      "data:image/png;base64,AAA",
    );
  });

  it("screenshot: reports 'No browser open' when the bridge has no image", async () => {
    installBridge({ browserScreenshot: vi.fn().mockResolvedValue({ ok: true }) });
    await runAction(actionEvent("screenshot"));
    expect((postedResult().result as { error: string }).error).toMatch(/No browser open/);
  });

  it("snapshot: parses the executed JSON tree", async () => {
    const bridge = installBridge({
      browserPerformAction: vi
        .fn()
        .mockResolvedValue({ ok: true, result: JSON.stringify({ snapshot_id: "s1", tree: "x" }) }),
    });
    await runAction(actionEvent("snapshot"));
    expect(bridge.browserPerformAction).toHaveBeenCalledWith("conv_relay", "snapshot", undefined);
    expect((postedResult().result as { data: { snapshot_id: string } }).data.snapshot_id).toBe(
      "s1",
    );
  });

  it("snapshot: reports a parse error on non-JSON output", async () => {
    installBridge({
      browserPerformAction: vi.fn().mockResolvedValue({ ok: true, result: "not json" }),
    });
    await runAction(actionEvent("snapshot"));
    expect((postedResult().result as { error: string }).error).toMatch(/snapshot parse failed/);
  });

  it.each(legacyActions.requests)(
    "supports an older desktop's $action transport with its frozen template",
    async ({ action, args, script }) => {
      const browserExecute = vi.fn().mockResolvedValue({ ok: true, result: "{}" });
      installBridge({ browserPerformAction: undefined, browserExecute });
      await runAction(actionEvent(action, args));
      expect(browserExecute).toHaveBeenCalledWith(CONV, script);
      expect(postedResult().result).toMatchObject({ ok: true });
    },
  );

  it("prefers typed actions when a desktop also offers legacy compatibility", async () => {
    const browserExecute = vi.fn();
    const bridge = installBridge({ browserExecute });
    await runAction(actionEvent("click", { ref: 1 }));
    expect(bridge.browserPerformAction).toHaveBeenCalledWith(CONV, "click", { ref: 1 });
    expect(browserExecute).not.toHaveBeenCalled();
  });

  it.each([
    { action: "click", args: { ref: 7, snapshot_id: "snap-9" } },
    { action: "click", args: { selector: "button.submit" } },
    { action: "type", args: { ref: 3, text: "hello" } },
  ])("forwards $action with $args and returns its result", async ({ action, args }) => {
    const bridge = installBridge();
    await runAction(actionEvent(action, args));
    expect(bridge.browserPerformAction).toHaveBeenCalledWith("conv_relay", action, args);
    expect((postedResult().result as { ok: boolean }).ok).toBe(true);
  });

  it("click: surfaces the in-page execute error", async () => {
    installBridge({
      browserPerformAction: vi
        .fn()
        .mockResolvedValue({ ok: false, error: "selector not found: x" }),
    });
    await runAction(actionEvent("click", { selector: "x" }));
    expect((postedResult().result as { error: string }).error).toBe("selector not found: x");
  });

  it("unknown action is reported, not dispatched", async () => {
    installBridge();
    await runAction(actionEvent("teleport"));
    expect((postedResult().result as { error: string }).error).toMatch(
      /Unknown browser action: teleport/,
    );
  });

  it.each(["snapshot", "click", "type"])("%s: missing browser action bridge", async (action) => {
    installBridge({ browserPerformAction: undefined });
    await runAction(actionEvent(action, { ref: 1, text: "x" }));
    expect((postedResult().result as { error: string }).error).toMatch(
      /does not support the browser pane/,
    );
  });

  it("navigate: missing open bridge → 'does not support the browser pane'", async () => {
    installBridge({ browserOpenOrNavigate: undefined });
    await runAction(actionEvent("navigate", { url: "https://x" }));
    expect((postedResult().result as { error: string }).error).toMatch(
      /does not support the browser pane/,
    );
  });

  it("dispatch surfaces a thrown in-page/IPC error as {ok:false} (outer catch)", async () => {
    installBridge({
      browserPerformAction: vi.fn().mockRejectedValue(new Error("execute blew up")),
    });
    await runAction(actionEvent("click", { selector: "x" }));
    expect((postedResult().result as { ok: boolean; error: string }).error).toBe("execute blew up");
  });
});

describe("useBrowserAgentRelay — result POST resilience", () => {
  it("swallows a failing result POST (best-effort; server timeout covers it)", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    installBridge();
    // Claim wins, but the result POST rejects — must not throw out of the handler.
    authenticatedFetch
      .mockResolvedValueOnce(WON)
      .mockRejectedValueOnce(new Error("result POST network error"));

    renderRelay();
    emitBrowserActionRequest(actionEvent("screenshot"), CONV);

    await vi.waitFor(() => {
      // Both the claim and the (failed) result POST were attempted.
      expect(authenticatedFetch).toHaveBeenCalledTimes(2);
    });
    // The postResult catch logged rather than throwing.
    await vi.waitFor(() => expect(warn).toHaveBeenCalled());
    warn.mockRestore();
  });

  it("does nothing when the shell exposes no bridge at handler time", async () => {
    // isElectronShell() is mocked true (hook registers), but omnigentDesktop is
    // absent — getBrowserDesktop() returns null, so the handler bails before claim.
    (window as unknown as { omnigentDesktop?: unknown }).omnigentDesktop = undefined;

    renderRelay();
    emitBrowserActionRequest(actionEvent("screenshot"), CONV);
    await Promise.resolve();
    await Promise.resolve();

    expect(authenticatedFetch).not.toHaveBeenCalled();
  });
});

describe("useBrowserAgentRelay — privileged reads", () => {
  beforeEach(() => authenticatedFetch.mockResolvedValue(WON));

  it.each(
    ["screenshot", "snapshot", "click", "type"].flatMap((action) => [
      { action, privilege: { hostIsThisMachine: true } },
      { action, privilege: { hostIsThisMachine: false, sshPreviewHost: true } },
      { action, privilege: { hostIsThisMachine: false, trustedRemotePreviewHost: true } },
    ]),
  )(
    "fetches a fresh host for $action after a privileged navigation ($privilege)",
    async ({ action, privilege }) => {
      const bridge = installBridge({
        browserOpenOrNavigate: vi.fn().mockResolvedValue({ ok: true, ...privilege }),
        browserHasView: vi.fn().mockResolvedValue({ exists: true, ...privilege }),
        browserPerformAction: vi.fn().mockResolvedValue({ ok: true, result: "{}" }),
      });
      const client = new QueryClient();
      client.setQueryData(["session", CONV], {
        id: CONV,
        hostId: "local-host",
        parentSessionId: null,
      });
      getSessionSlim.mockResolvedValue({ id: CONV, hostId: "local-host", parentSessionId: null });
      renderRelay(CONV, client);
      emitBrowserActionRequest(
        actionEvent("navigate", { url: "http://127.0.0.1:5173" }, "nav"),
        CONV,
      );
      await vi.waitFor(() => expect(postedResult().result).toHaveProperty("ok", true));
      expect(getSessionSlim).toHaveBeenCalledExactlyOnceWith(CONV);
      getSessionSlim.mockResolvedValue({ id: CONV, hostId: "remote-host", parentSessionId: null });
      emitBrowserActionRequest(actionEvent(action, { ref: "e1", text: "hello" }, "read"), CONV);
      const opts = {
        sessionHostProtocol: 1,
        sshPreviewProtocol: 1,
        trustedRemotePreviewProtocol: 1,
        sourceHostId: "remote-host",
      };
      await vi.waitFor(() => {
        if (action === "screenshot")
          expect(bridge.browserScreenshot).toHaveBeenCalledWith(CONV, opts);
        else
          expect(bridge.browserPerformAction).toHaveBeenCalledWith(
            CONV,
            action,
            action === "snapshot" ? undefined : { ref: "e1", text: "hello" },
            opts,
          );
      });
      expect(getSessionSlim).toHaveBeenCalledTimes(2);
    },
  );

  it("a second window with stale cached metadata sends the current host for an existing local view", async () => {
    const browserHasView = vi.fn().mockResolvedValue({ exists: true, hostIsThisMachine: true });
    const bridge = installBridge({ browserHasView });
    const firstClient = new QueryClient();
    firstClient.setQueryData(["session", CONV], {
      id: CONV,
      hostId: "local-host",
      parentSessionId: null,
    });
    const firstWindow = renderRelay(CONV, firstClient);
    firstWindow.unmount();
    const secondClient = new QueryClient();
    secondClient.setQueryData(["session", CONV], firstClient.getQueryData(["session", CONV]));
    getSessionSlim.mockResolvedValue({ id: CONV, hostId: "remote-host", parentSessionId: null });
    await runAction(actionEvent("screenshot"), { client: secondClient });
    expect(browserHasView).toHaveBeenCalledWith(CONV);
    expect(getSessionSlim).toHaveBeenCalledExactlyOnceWith(CONV);
    expect(bridge.browserScreenshot).toHaveBeenCalledWith(CONV, {
      sessionHostProtocol: 1,
      sshPreviewProtocol: 1,
      trustedRemotePreviewProtocol: 1,
      sourceHostId: "remote-host",
    });
  });

  it.each([{ exists: true, hostIsThisMachine: false }, { exists: false }])(
    "skips host revalidation for view status %j",
    async (status) => {
      const bridge = installBridge({ browserHasView: vi.fn().mockResolvedValue(status) });
      renderRelay();
      emitBrowserActionRequest(actionEvent("screenshot", {}, "screen"), CONV);
      await vi.waitFor(() =>
        expect(bridge.browserScreenshot).toHaveBeenCalledExactlyOnceWith(CONV),
      );
      emitBrowserActionRequest(actionEvent("click", { ref: "e1" }, "click"), CONV);
      await vi.waitFor(() =>
        expect(bridge.browserPerformAction).toHaveBeenCalledExactlyOnceWith(CONV, "click", {
          ref: "e1",
        }),
      );
      expect(getSessionSlim).not.toHaveBeenCalled();
    },
  );

  it.each(["screenshot", "snapshot", "click", "type"])(
    "retries %s once with fresh host options if the view becomes local after the probe",
    async (action) => {
      const error = "Current session host is required to read this browser view";
      const call = vi.fn().mockResolvedValueOnce({ ok: false, error }).mockResolvedValue({
        ok: true,
        result: "{}",
        dataUrl: "data:image/png;base64,AAA",
      });
      installBridge({ browserScreenshot: call, browserPerformAction: call });
      getSessionSlim.mockResolvedValue({ id: CONV, hostId: "fresh-host", parentSessionId: null });
      await runAction(actionEvent(action));
      expect(call).toHaveBeenCalledTimes(2);
      expect(call.mock.calls[0]).toEqual(
        action === "screenshot" ? [CONV] : [CONV, action, action === "snapshot" ? undefined : {}],
      );
      expect(call.mock.calls[1].at(-1)).toEqual({
        sessionHostProtocol: 1,
        sshPreviewProtocol: 1,
        trustedRemotePreviewProtocol: 1,
        sourceHostId: "fresh-host",
      });
      expect(getSessionSlim).toHaveBeenCalledExactlyOnceWith(CONV);
      expect(postedResult().result).toHaveProperty("ok", true);
    },
  );

  it("does not retry a desktop action after unmount during the retry host lookup", async () => {
    const browserScreenshot = vi.fn().mockResolvedValue({
      ok: false,
      error: "Current session host is required to read this browser view",
    });
    const bridge = installBridge({ browserScreenshot });
    let resolveHost!: (source: unknown) => void;
    getSessionSlim.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveHost = resolve;
        }),
    );
    const hook = renderRelay();
    emitBrowserActionRequest(actionEvent("screenshot"), CONV);
    await vi.waitFor(() => expect(getSessionSlim).toHaveBeenCalledExactlyOnceWith(CONV));
    expect(browserScreenshot).toHaveBeenCalledExactlyOnceWith(CONV);
    hook.unmount();
    resolveHost({ id: CONV, hostId: "local-host", parentSessionId: null });
    await vi.waitFor(() =>
      expect(postedResult().result).toEqual({
        ok: false,
        error: "browser relay context changed",
      }),
    );
    expect(browserScreenshot).toHaveBeenCalledExactlyOnceWith(CONV);
    expect(bridge.browserPerformAction).not.toHaveBeenCalled();
  });

  it.each([
    {
      privileged: false,
      error: "Current session host is required to read this browser view",
      calls: 2,
    },
    {
      privileged: true,
      error: "Current session host is required to read this browser view",
      calls: 1,
    },
    { privileged: false, error: "different error", calls: 1 },
  ])(
    "does not loop or retry unrelated/already validated failures: %j",
    async ({ privileged, error, calls }) => {
      const browserScreenshot = vi.fn().mockResolvedValue({ ok: false, error });
      installBridge({
        browserScreenshot,
        browserHasView: vi.fn().mockResolvedValue({ exists: true, hostIsThisMachine: privileged }),
      });
      await runAction(actionEvent("screenshot"));
      expect(browserScreenshot).toHaveBeenCalledTimes(calls);
      expect(getSessionSlim).toHaveBeenCalledTimes(privileged || calls === 2 ? 1 : 0);
      expect(postedResult().result).toEqual({ ok: false, error });
    },
  );

  it("omits host options when a navigation lookup fails", async () => {
    const bridge = installBridge();
    setSessionHost(CONV, "stale-local-host");
    getSessionSlim.mockRejectedValue(new Error("session unavailable"));
    await runAction(actionEvent("navigate", { url: "https://example.com" }));
    expect(bridge.browserOpenOrNavigate).toHaveBeenCalledExactlyOnceWith(
      CONV,
      "https://example.com",
      undefined,
      { force: true, agent: true },
    );
  });

  it.each([16, 17])("bounds host resolution with the binding at hop %i", async (hostHop) => {
    const bridge = installBridge();
    getSessionSlim.mockImplementation((id: string) => {
      const hop = id === CONV ? 1 : Number(id.slice("ancestor-".length));
      return Promise.resolve({
        id,
        hostId: hop === hostHop ? "local-host" : null,
        parentSessionId: `ancestor-${hop + 1}`,
      });
    });
    await runAction(actionEvent("navigate", { url: "https://example.com" }));
    expect(getSessionSlim).toHaveBeenCalledTimes(16);
    expect(bridge.browserOpenOrNavigate).toHaveBeenCalledExactlyOnceWith(
      CONV,
      "https://example.com",
      undefined,
      {
        force: true,
        agent: true,
        ...(hostHop === 16 ? { sourceHostId: "local-host", sessionHostProtocol: 1 } : {}),
      },
    );
  });

  it("sends an explicit unknown host when fresh resolution fails", async () => {
    const bridge = installBridge({
      browserHasView: vi.fn().mockResolvedValue({ exists: true, hostIsThisMachine: true }),
    });
    getSessionSlim.mockRejectedValue(new Error("session unavailable"));
    await runAction(actionEvent("screenshot"));
    expect(bridge.browserScreenshot).toHaveBeenCalledWith(CONV, {
      sessionHostProtocol: 1,
      sshPreviewProtocol: 1,
      trustedRemotePreviewProtocol: 1,
      sourceHostId: null,
    });
  });

  it("revalidates the host when the view privilege probe rejects", async () => {
    const bridge = installBridge({
      browserHasView: vi.fn().mockRejectedValue(new Error("view unavailable")),
    });
    const client = new QueryClient();
    client.setQueryData(["session", CONV], {
      id: CONV,
      hostId: "local-host",
      parentSessionId: null,
    });
    getSessionSlim.mockResolvedValue({ id: CONV, hostId: "remote-host", parentSessionId: null });
    await runAction(actionEvent("screenshot"), { client });
    expect(getSessionSlim).toHaveBeenCalledExactlyOnceWith(CONV);
    expect(bridge.browserScreenshot).toHaveBeenCalledWith(CONV, {
      sessionHostProtocol: 1,
      sshPreviewProtocol: 1,
      trustedRemotePreviewProtocol: 1,
      sourceHostId: "remote-host",
    });
  });
});

describe("fetchSessionHostId — concurrent walks", () => {
  it("shares one ancestry walk, populates every caller's cache, and refetches after completion", async () => {
    const child = { id: CONV, hostId: null, parentSessionId: "parent" };
    const parent = { id: "parent", hostId: "local", parentSessionId: null };
    getSessionSlim.mockImplementation(async (id: string) => (id === CONV ? child : parent));
    const firstClient = new QueryClient();
    const secondClient = new QueryClient();
    expect(
      await Promise.all([
        fetchSessionHostId(CONV, { queryClient: firstClient }),
        fetchSessionHostId(CONV, { queryClient: secondClient }),
      ]),
    ).toEqual(["local", "local"]);
    expect(getSessionSlim.mock.calls).toEqual([[CONV], ["parent"]]);
    for (const client of [firstClient, secondClient]) {
      expect(client.getQueryData(["session", CONV])).toEqual(child);
      expect(client.getQueryData(["session", "parent"])).toEqual(parent);
    }
    getSessionSlim.mockResolvedValue({ ...child, hostId: "moved" });
    expect(await fetchSessionHostId(CONV)).toBe("moved");
    expect(getSessionSlim).toHaveBeenCalledTimes(3);
  });

  it("keeps different sessions independent and forgets a failed walk", async () => {
    getSessionSlim.mockImplementation(async (id: string) => {
      if (id === CONV) throw new Error("unavailable");
      return { id, hostId: "other-host", parentSessionId: null };
    });
    expect(
      await Promise.all([
        fetchSessionHostId(CONV),
        fetchSessionHostId(CONV),
        fetchSessionHostId("other"),
      ]),
    ).toEqual([null, null, "other-host"]);
    expect(getSessionSlim.mock.calls).toEqual([[CONV], ["other"]]);
    getSessionSlim.mockResolvedValue({ id: CONV, hostId: "recovered", parentSessionId: null });
    expect(await fetchSessionHostId(CONV)).toBe("recovered");
    expect(getSessionSlim).toHaveBeenCalledTimes(3);
  });
});

describe("useBrowserAgentRelay — the desktop's Mac Chrome", () => {
  const DEVICE = "mac-11111111-2222-3333-4444-555555555555";

  function installMacChrome(
    consent: boolean | null,
    agentResult: Record<string, unknown> = { ok: true },
    extra: Record<string, unknown> = {},
  ) {
    const macChrome = {
      version: 1,
      loopbackAnyHost: true,
      deviceId: vi.fn().mockResolvedValue(DEVICE),
      consent: vi.fn(async (_session: string, op: string) => {
        if (op === "get") return consent;
        if (op === "ask") return consent ?? true;
        return true;
      }),
      agent: vi.fn().mockResolvedValue(agentResult),
      ...extra,
    };
    const bridge = installBridge({ macChrome });
    return { bridge, macChrome };
  }

  const macEvent = (
    action: string,
    args: Record<string, unknown>,
    boundDevice: string | null,
    actionId = "baction_mac",
  ): BrowserActionRequestEvent => ({
    ...actionEvent(action, args, actionId),
    macChromeEligible: true,
    boundDevice,
  });

  const claimBodies = () =>
    authenticatedFetch.mock.calls
      .filter((c) => String(c[0]).includes("/browser/action_claim/"))
      .map((c) => (c[1] as { body?: string }).body ?? null);

  it("claims for this device and runs the action on the Mac's Chrome once allowed", async () => {
    const { bridge, macChrome } = installMacChrome(true);
    authenticatedFetch
      .mockResolvedValueOnce(WON)
      .mockResolvedValue(jsonResponse({ resolved: true }));
    await runAction(macEvent("navigate", { url: "https://example.com" }, DEVICE));
    expect(claimBodies()).toEqual([JSON.stringify({ executor: "mac_chrome", device_id: DEVICE })]);
    expect(macChrome.agent).toHaveBeenCalledWith(
      expect.objectContaining({ sessionId: CONV, op: "navigate", url: "https://example.com" }),
    );
    expect(bridge.browserOpenOrNavigate).not.toHaveBeenCalled();
    expect(postedResult()).toEqual({
      result: { ok: true, data: { final_url: "https://example.com" } },
      claim_token: "tok_1",
    });
  });

  it("keeps sending the session's host to an older desktop, which decides localhost by it", async () => {
    getSessionSlim.mockImplementation(async (id: string) => ({
      id,
      hostId: "devbox-host",
      parentSessionId: null,
    }));
    const { macChrome } = installMacChrome(true, { ok: true }, { loopbackAnyHost: undefined });
    authenticatedFetch
      .mockResolvedValueOnce(WON)
      .mockResolvedValue(jsonResponse({ resolved: true }));
    await runAction(macEvent("navigate", { url: "http://localhost:3000/" }, DEVICE));
    const [request] = macChrome.agent.mock.calls.map((call) => call[0]);
    expect(request.hostOptions).toMatchObject({
      sessionHostProtocol: 1,
      sshPreviewProtocol: 1,
      trustedRemotePreviewProtocol: 1,
      sourceHostId: "devbox-host",
    });
  });

  it("does not run on the Mac's Chrome once the relay unmounts during the session's host lookup", async () => {
    const { macChrome } = installMacChrome(true);
    authenticatedFetch.mockResolvedValue(WON);
    let resolve!: (source: unknown) => void;
    getSessionSlim.mockImplementation(
      () =>
        new Promise((r) => {
          resolve = r;
        }),
    );
    const hook = renderRelay();
    emitBrowserActionRequest(macEvent("navigate", { url: "https://example.com" }, DEVICE), CONV);
    await vi.waitFor(() => expect(getSessionSlim).toHaveBeenCalledWith(CONV));
    hook.unmount();
    resolve({ id: CONV, hostId: "devbox-host", parentSessionId: null });
    await vi.waitFor(() =>
      expect(postedResult().result).toEqual({
        ok: false,
        error: "browser relay context changed",
      }),
    );
    expect(macChrome.agent).not.toHaveBeenCalled();
  });

  it("asks for consent only once it holds the action", async () => {
    const { macChrome } = installMacChrome(null, { ok: true, result: '{"title":"T"}' });
    authenticatedFetch
      .mockResolvedValueOnce(WON)
      .mockResolvedValue(jsonResponse({ resolved: true }));
    await runAction(macEvent("snapshot", {}, DEVICE));
    const ask = macChrome.consent.mock.calls.findIndex((c) => c[1] === "ask");
    const askOrder = macChrome.consent.mock.invocationCallOrder[ask];
    const claimOrder = authenticatedFetch.mock.invocationCallOrder[0];
    expect(claimOrder).toBeLessThan(askOrder);
    expect(macChrome.consent).toHaveBeenCalledWith(CONV, "ask");
    expect(postedResult().result).toEqual({ ok: true, data: { title: "T" } });
  });

  it("declines an action the user already said no to, so the embedded claim wins at once", async () => {
    const { bridge, macChrome } = installMacChrome(false);
    authenticatedFetch
      .mockResolvedValueOnce(jsonResponse({ claimed: false, declined: true }))
      .mockResolvedValueOnce(jsonResponse({ claimed: true, claim_token: "tok_embedded" }))
      .mockResolvedValue(jsonResponse({ resolved: true }));
    const fallbacks: string[] = [];
    const unsubscribe = onEmbeddedFallback((_session, action) => fallbacks.push(action));
    await runAction(macEvent("navigate", { url: "https://example.com" }, DEVICE));
    unsubscribe();
    expect(claimBodies()).toEqual([
      JSON.stringify({ executor: "mac_chrome", device_id: DEVICE, decline: true }),
      null,
    ]);
    expect(macChrome.consent).not.toHaveBeenCalledWith(CONV, "ask");
    expect(macChrome.agent).not.toHaveBeenCalled();
    expect(bridge.browserOpenOrNavigate).toHaveBeenCalled();
    expect(postedResult().claim_token).toBe("tok_embedded");
    expect(fallbacks).toEqual(["navigate"]);
  });

  it("declines where Chrome can't run, without asking", async () => {
    const { macChrome } = installMacChrome(
      null,
      { ok: true },
      {
        available: vi.fn().mockResolvedValue({ ok: false, reason: "chrome_not_installed" }),
      },
    );
    authenticatedFetch
      .mockResolvedValueOnce(jsonResponse({ claimed: false, declined: true }))
      .mockResolvedValueOnce(jsonResponse({ claimed: true, claim_token: "tok_embedded" }))
      .mockResolvedValue(jsonResponse({ resolved: true }));
    await runAction(macEvent("navigate", { url: "https://example.com" }, DEVICE));
    expect(JSON.parse(claimBodies()[0] as string)).toMatchObject({ decline: true });
    expect(macChrome.consent).not.toHaveBeenCalledWith(CONV, "ask");
    expect(postedResult().claim_token).toBe("tok_embedded");
  });

  it("runs the action in the embedded browser when the user declines, with the same claim", async () => {
    const { bridge, macChrome } = installMacChrome(
      null,
      { ok: true },
      {
        consent: vi.fn(async (_session: string, op: string) => (op === "get" ? null : false)),
      },
    );
    authenticatedFetch
      .mockResolvedValueOnce(WON)
      .mockResolvedValue(jsonResponse({ resolved: true }));
    await runAction(macEvent("navigate", { url: "https://example.com" }, DEVICE));
    expect(macChrome.agent).not.toHaveBeenCalled();
    expect(bridge.browserOpenOrNavigate).toHaveBeenCalled();
    expect(claimBodies()).toHaveLength(1);
    expect(postedResult().claim_token).toBe("tok_1");
  });

  it("refuses a session the user stopped using the Mac's Chrome at once, without asking", async () => {
    const { bridge, macChrome } = installMacChrome(null);
    noteMacChromeRevoked(CONV, true);
    try {
      authenticatedFetch
        .mockResolvedValueOnce(WON)
        .mockResolvedValue(jsonResponse({ resolved: true }));
      await runAction(macEvent("navigate", { url: "https://example.com" }, DEVICE));
    } finally {
      noteMacChromeRevoked(CONV, false);
    }
    expect(macChrome.consent).not.toHaveBeenCalledWith(CONV, "ask");
    expect(macChrome.agent).not.toHaveBeenCalled();
    expect(bridge.browserOpenOrNavigate).not.toHaveBeenCalled();
    expect(postedResult()).toEqual({
      result: { ok: false, error: MAC_CHROME_REVOKED_ERROR },
      claim_token: "tok_1",
    });
  });

  it("says the consent dialog is still open, rather than letting the action time out", async () => {
    const { bridge, macChrome } = installMacChrome(null);
    const realNow = Date.now;
    macChrome.consent.mockImplementation((_session: string, op: string) => {
      // The dialog is up and nobody answers; by the ask, the agent's time is nearly out.
      if (op === "get") {
        const late = realNow() + 27_000;
        Date.now = () => late;
        return Promise.resolve(null);
      }
      return new Promise(() => {});
    });
    try {
      authenticatedFetch
        .mockResolvedValueOnce(WON)
        .mockResolvedValue(jsonResponse({ resolved: true }));
      await runAction(macEvent("navigate", { url: "https://example.com" }, DEVICE, "baction_open"));
    } finally {
      Date.now = realNow;
    }
    expect(macChrome.agent).not.toHaveBeenCalled();
    expect(bridge.browserOpenOrNavigate).not.toHaveBeenCalled();
    expect(postedResult().result).toEqual({ ok: false, error: MAC_CHROME_CONSENT_PENDING_ERROR });
  });

  it("falls back to an embedded claim when the server refuses the Mac Chrome claim", async () => {
    const { bridge, macChrome } = installMacChrome(true);
    authenticatedFetch
      .mockResolvedValueOnce(jsonResponse({ claimed: false, refused: "binding_changed" }))
      .mockResolvedValueOnce(jsonResponse({ claimed: true, claim_token: "tok_embedded" }))
      .mockResolvedValue(jsonResponse({ resolved: true }));
    const fallbacks: string[] = [];
    const unsubscribe = onEmbeddedFallback((_session, action) => fallbacks.push(action));
    await runAction(macEvent("navigate", { url: "https://example.com" }, DEVICE));
    unsubscribe();
    // The Browser pane was skipped for a Mac run; the embedded one shows it after all.
    expect(fallbacks).toEqual(["navigate"]);
    expect((postedResult().result as { notice?: string }).notice).toMatch(
      /isn't set to run on this desktop's Mac Chrome now/,
    );
    expect(claimBodies()).toEqual([
      JSON.stringify({ executor: "mac_chrome", device_id: DEVICE }),
      null,
    ]);
    expect(macChrome.agent).not.toHaveBeenCalled();
    expect(bridge.browserOpenOrNavigate).toHaveBeenCalled();
    expect(postedResult().claim_token).toBe("tok_embedded");
  });

  it("tells the agent a shared session runs embedded, when the server refuses it the Mac's Chrome", async () => {
    const { bridge, macChrome } = installMacChrome(true);
    authenticatedFetch
      .mockResolvedValueOnce(jsonResponse({ claimed: false, refused: "shared" }))
      .mockResolvedValueOnce(jsonResponse({ claimed: true, claim_token: "tok_embedded" }))
      .mockResolvedValue(jsonResponse({ resolved: true }));
    await runAction(macEvent("navigate", { url: "https://example.com" }, DEVICE));
    expect(macChrome.agent).not.toHaveBeenCalled();
    expect(bridge.browserOpenOrNavigate).toHaveBeenCalled();
    expect(postedResult()).toEqual({
      result: {
        ok: true,
        data: { final_url: "https://example.com" },
        notice:
          "Ran in the desktop's embedded browser, not the session owner's Mac Chrome: only a session its owner doesn't share runs on the owner's Mac Chrome.",
      },
      claim_token: "tok_embedded",
    });
  });

  /** A Response-like stub with a status, for routes the relay reads it from. */
  function statusResponse(status: number, body: unknown = {}): Response {
    return {
      ok: status >= 200 && status < 300,
      status,
      json: () => Promise.resolve(body),
    } as unknown as Response;
  }

  /**
   * The server for a session no desktop was bound to when the action was issued: the
   * embedded claim wins; the binding PUT with `if_unbound` binds only while unbound, under
   * a new generation; the promotion checks the live binding against the caller's bind, or
   * answers `refuse` (the session shared since, the feature off…).
   */
  function unboundServer({
    refuse,
    putStatus = 200,
    putHangs = false,
    oldServer = false,
    promoteHangs = false,
  }: {
    refuse?: string;
    putStatus?: number;
    putHangs?: boolean;
    oldServer?: boolean;
    promoteHangs?: boolean;
  } = {}) {
    const server = {
      binding: null as { device: string; generation: string } | null,
      generations: 0,
      bind(device: string) {
        server.generations += 1;
        server.binding = { device, generation: `gen_${server.generations}` };
      },
      promotions: [] as Record<string, unknown>[],
      beforePromote: null as (() => void) | null,
    };
    authenticatedFetch.mockImplementation(
      async (url: string, init?: { method?: string; body?: string }) => {
        if (url.includes("/action_claim/")) {
          return jsonResponse({ claimed: true, claim_token: "tok_embedded" });
        }
        if (url.endsWith("/chrome_browser/desktop/bind_if_unbound")) {
          if (oldServer) return statusResponse(404);
          if (putHangs) return new Promise(() => {});
          if (putStatus !== 200) return statusResponse(putStatus);
          const body = JSON.parse(init?.body ?? "{}") as { device_id: string };
          if (server.binding !== null && server.binding.device !== body.device_id) {
            return statusResponse(409);
          }
          if (server.binding === null) server.bind(body.device_id);
          return statusResponse(200, {
            device_id: body.device_id,
            generation: server.binding?.generation,
          });
        }
        if (url.endsWith("/chrome_browser/desktop")) {
          // The plain PUT moves a bound session: the desktop never sends it on its own.
          if (init?.method === "PUT") throw new Error("unexpected unconditional bind");
          return jsonResponse({ device_id: server.binding?.device ?? null });
        }
        if (url.includes("/action_promote/")) {
          server.beforePromote?.();
          if (promoteHangs) return new Promise(() => {});
          const body = JSON.parse(init?.body ?? "{}") as Record<string, string>;
          server.promotions.push(body);
          const refused =
            refuse ??
            (server.binding === null
              ? "not_bound"
              : server.binding.device !== body.device_id
                ? "wrong_device"
                : server.binding.generation !== body.generation
                  ? "binding_changed"
                  : undefined);
          return jsonResponse(refused ? { promoted: false, refused } : { promoted: true });
        }
        return jsonResponse({ resolved: true });
      },
    );
    return server;
  }

  const bindingPuts = () =>
    authenticatedFetch.mock.calls
      .filter((c) => String(c[0]).endsWith("/bind_if_unbound"))
      .map((c) => JSON.parse((c[1] as { body: string }).body) as unknown);

  const callOrder = (url: string) =>
    authenticatedFetch.mock.invocationCallOrder[
      authenticatedFetch.mock.calls.findIndex((c) => String(c[0]).includes(url))
    ];

  it("asks an unbound session's owner before its first action, which runs on the Mac's Chrome once allowed", async () => {
    const session = "conv_offer_owner";
    const { bridge, macChrome } = installMacChrome(null, {
      ok: true,
      result: '{"url":"https://example.com/"}',
    });
    const server = unboundServer();
    const heard: string[] = [];
    const fallbacks: string[] = [];
    const stopHeard = onMacChromeAction((_session, action) => heard.push(action));
    const stopFallbacks = onEmbeddedFallback((_session, action) => fallbacks.push(action));
    await runAction(macEvent("navigate", { url: "https://example.com" }, null, "baction_first"), {
      source: session,
    });
    stopHeard();
    stopFallbacks();
    // Held first (the server waits only a moment for a claim), then asked, then bound.
    const ask = macChrome.consent.mock.calls.findIndex((c) => c[1] === "ask");
    expect(callOrder("/action_claim/")).toBeLessThan(
      macChrome.consent.mock.invocationCallOrder[ask],
    );
    expect(bindingPuts()).toEqual([{ device_id: DEVICE }]);
    // The same lease, promoted under that bind, after the session's host lookup and before
    // anything runs.
    expect(server.promotions).toEqual([
      { claim_token: "tok_embedded", device_id: DEVICE, generation: "gen_1" },
    ]);
    const promoted = callOrder("/action_promote/");
    expect(Math.max(...getSessionSlim.mock.invocationCallOrder)).toBeLessThan(promoted);
    expect(promoted).toBeLessThan(macChrome.agent.mock.invocationCallOrder[0]);
    expect(macChrome.agent).toHaveBeenCalledWith(
      expect.objectContaining({
        sessionId: session,
        op: "navigate",
        url: "https://example.com",
        actionId: "baction_first",
        claimToken: "tok_embedded",
      }),
    );
    expect(bridge.browserOpenOrNavigate).not.toHaveBeenCalled();
    expect(postedResult()).toEqual({
      result: { ok: true, data: { final_url: "https://example.com" } },
      claim_token: "tok_embedded",
    });
    expect(heard).toEqual(["navigate"]);
    expect(fallbacks).toEqual([]);
  });

  it("runs an unbound session's first action embedded, once, when the owner says no", async () => {
    const session = "conv_offer_declined";
    const { bridge, macChrome } = installMacChrome(
      null,
      { ok: true },
      {
        consent: vi.fn(async (_session: string, op: string) => (op === "get" ? null : false)),
      },
    );
    const server = unboundServer();
    const fallbacks: string[] = [];
    const stop = onEmbeddedFallback((_session, action) => fallbacks.push(action));
    await runAction(
      macEvent("navigate", { url: "https://example.com" }, null, "baction_declined"),
      { source: session },
    );
    stop();
    expect(macChrome.consent).toHaveBeenCalledWith(session, "ask");
    expect(macChrome.agent).not.toHaveBeenCalled();
    expect(bridge.browserOpenOrNavigate).toHaveBeenCalledTimes(1);
    expect(bindingPuts()).toEqual([]);
    expect(server.promotions).toEqual([]);
    expect(postedResult()).toEqual({
      result: { ok: true, data: { final_url: "https://example.com" } },
      claim_token: "tok_embedded",
    });
    expect(
      authenticatedFetch.mock.calls.filter((c) => String(c[0]).includes("/action_result/")),
    ).toHaveLength(1);
    // The Browser pane skipped for a routed action shows the embedded run.
    expect(fallbacks).toEqual(["navigate"]);
  });

  it.each([
    { refuse: "shared", why: /only a session its owner doesn't share/ },
    { refuse: "turned_off", why: /has the Mac's Chrome turned off/ },
    { refuse: "not_owner", why: /only the session's owner's desktop/ },
  ])(
    "runs an allowed first action embedded, saying why, when the server refuses its promotion ($refuse)",
    async ({ refuse, why }) => {
      const session = `conv_offer_refused_${refuse}`;
      const { bridge, macChrome } = installMacChrome(null);
      const server = unboundServer({ refuse });
      const heard: string[] = [];
      const stop = onMacChromeAction((_session, action) => heard.push(action));
      await runAction(
        macEvent("navigate", { url: "https://example.com" }, null, `baction_${refuse}`),
        { source: session },
      );
      stop();
      // The Chrome tab is shown only for a run there.
      expect(heard).toEqual([]);
      expect(server.promotions).toHaveLength(1);
      expect(macChrome.agent).not.toHaveBeenCalled();
      expect(bridge.browserOpenOrNavigate).toHaveBeenCalledTimes(1);
      const { result, claim_token: token } = postedResult() as {
        result: { ok: boolean; notice?: string };
        claim_token: string;
      };
      expect(token).toBe("tok_embedded");
      expect(result.ok).toBe(true);
      expect(result.notice).toMatch(why);
    },
  );

  it.each(["expired", "wrong_token"])(
    "runs nothing when the promotion says the lease is gone (%s)",
    async (refuse) => {
      const session = `conv_offer_lease_${refuse}`;
      const { bridge, macChrome } = installMacChrome(null);
      unboundServer({ refuse });
      await runAction(
        macEvent("navigate", { url: "https://example.com" }, null, `baction_lease_${refuse}`),
        { source: session },
      );
      expect(macChrome.agent).not.toHaveBeenCalled();
      expect(bridge.browserOpenOrNavigate).not.toHaveBeenCalled();
      expect(postedResult().result).toEqual({ ok: false, error: AGENT_ACTION_EXPIRED_ERROR });
    },
  );

  it("runs nothing when the relay goes away while the promotion is refused", async () => {
    const session = "conv_offer_gone_during_promote";
    const { bridge, macChrome } = installMacChrome(null);
    const server = unboundServer({ refuse: "shared" });
    const hook = renderRelay();
    server.beforePromote = () => hook.unmount();
    emitBrowserActionRequest(
      macEvent("navigate", { url: "https://example.com" }, null, "baction_gone"),
      session,
    );
    await vi.waitFor(() =>
      expect(postedResult().result).toEqual({
        ok: false,
        error: "browser relay context changed",
      }),
    );
    expect(macChrome.agent).not.toHaveBeenCalled();
    expect(bridge.browserOpenOrNavigate).not.toHaveBeenCalled();
  });

  it("runs no advanced action when the switch goes off while the promotion is asked", async () => {
    writeBrowserAgentToolsEnabled(true);
    const session = "conv_offer_switch_off_during_promote";
    const { macChrome } = installMacChrome(null);
    getSessionSlim.mockImplementation(async (id: string) => ({
      id,
      hostId: null,
      parentSessionId: null,
      labels: { "omnigent.browser_agent_tools": "on" },
    }));
    const server = unboundServer();
    server.beforePromote = () => writeBrowserAgentToolsEnabled(false);
    try {
      await runAction(macEvent("hover", { ref: 1 }, null, "baction_switch_promote"), {
        source: session,
      });
    } finally {
      writeBrowserAgentToolsEnabled(true);
    }
    expect(server.promotions).toHaveLength(1);
    expect(macChrome.agent).not.toHaveBeenCalled();
    expect((postedResult().result as { error?: string }).error).toContain(
      "browser_hover is turned off",
    );
  });

  it("runs embedded, with time left, when the promotion doesn't answer", async () => {
    const session = "conv_offer_promote_hangs";
    const { bridge, macChrome } = installMacChrome(null);
    const realNow = Date.now;
    const server = unboundServer({ promoteHangs: true });
    server.beforePromote = () => {
      // The promotion stalls with the action's time running down.
      const late = realNow() + 24_000;
      Date.now = () => late;
    };
    try {
      await runAction(
        macEvent("navigate", { url: "https://example.com" }, null, "baction_promote_hangs"),
        { source: session },
      );
    } finally {
      Date.now = realNow;
    }
    expect(macChrome.agent).not.toHaveBeenCalled();
    expect(bridge.browserOpenOrNavigate).toHaveBeenCalledTimes(1);
    const { result } = postedResult() as { result: { ok: boolean; notice?: string } };
    expect(result.ok).toBe(true);
    expect(result.notice).toMatch(/the server didn't answer in time/);
  });

  it("doesn't say the dialog is open when the checks before it are slow", async () => {
    const session = "conv_offer_slow_preflight";
    const { bridge, macChrome } = installMacChrome(null);
    const realNow = Date.now;
    macChrome.consent.mockImplementation(async (_session: string, op: string) => {
      if (op !== "get") return true;
      // By the checks, the action's time is nearly out.
      const late = realNow() + 27_000;
      Date.now = () => late;
      return null;
    });
    const serve = (unboundServer(), authenticatedFetch.getMockImplementation()!);
    authenticatedFetch.mockImplementation(async (url: string, init?: { method?: string }) => {
      // The owner's binding read, before any dialog, stalls.
      if (url.endsWith("/chrome_browser/desktop") && !init?.method) return new Promise(() => {});
      return serve(url, init);
    });
    try {
      await runAction(
        macEvent("navigate", { url: "https://example.com" }, null, "baction_slow_preflight"),
        { source: session },
      );
    } finally {
      Date.now = realNow;
    }
    expect(macChrome.consent).not.toHaveBeenCalledWith(session, "ask");
    expect(macChrome.agent).not.toHaveBeenCalled();
    const { result } = postedResult() as { result: { error?: string; notice?: string } };
    expect(result.error).not.toBe(MAC_CHROME_CONSENT_PENDING_ERROR);
    expect(result.notice).toMatch(/checking whether it may run there took too long/);
    expect(bridge.browserOpenOrNavigate).toHaveBeenCalledTimes(1);
  });

  it("never binds unconditionally on a server without the conditional bind", async () => {
    const session = "conv_offer_old_server";
    const { bridge, macChrome } = installMacChrome(null);
    const server = unboundServer({ oldServer: true });
    await runAction(
      macEvent("navigate", { url: "https://example.com" }, null, "baction_old_server"),
      { source: session },
    );
    expect(bindingPuts()).toEqual([{ device_id: DEVICE }]);
    expect(
      authenticatedFetch.mock.calls.some((c) => (c[1] as { method?: string })?.method === "PUT"),
    ).toBe(false);
    expect(server.binding).toBeNull();
    expect(server.promotions).toEqual([]);
    expect(macChrome.agent).not.toHaveBeenCalled();
    expect(bridge.browserOpenOrNavigate).toHaveBeenCalledTimes(1);
  });

  it("runs on this Mac when another window here bound the session while the dialog was open", async () => {
    const session = "conv_offer_same_mac";
    const { bridge, macChrome } = installMacChrome(null);
    const server = unboundServer();
    macChrome.consent.mockImplementation(async (_session: string, op: string) => {
      if (op === "get") return null;
      // This Mac's other window opened the session's Chrome tab, which bound it here.
      server.bind(DEVICE);
      return true;
    });
    await runAction(
      macEvent("navigate", { url: "https://example.com" }, null, "baction_same_mac"),
      { source: session },
    );
    // That binding as it is, no new one, and the lease promoted under it.
    expect(server.generations).toBe(1);
    expect(server.promotions).toEqual([
      { claim_token: "tok_embedded", device_id: DEVICE, generation: "gen_1" },
    ]);
    expect(macChrome.agent).toHaveBeenCalled();
    expect(bridge.browserOpenOrNavigate).not.toHaveBeenCalled();
  });

  it("never takes a session another Mac bound while this one's dialog was open", async () => {
    const session = "conv_offer_other_mac";
    const { bridge, macChrome } = installMacChrome(null);
    const server = unboundServer();
    macChrome.consent.mockImplementation(async (_session: string, op: string) => {
      if (op === "get") return null;
      // The owner opened the session's Chrome tab on another Mac before answering here.
      server.bind("mac-other");
      return true;
    });
    await runAction(
      macEvent("navigate", { url: "https://example.com" }, null, "baction_other_mac"),
      { source: session },
    );
    expect(bindingPuts()).toEqual([{ device_id: DEVICE }]);
    expect(server.binding).toEqual({ device: "mac-other", generation: "gen_1" });
    expect(server.promotions).toEqual([]);
    expect(macChrome.agent).not.toHaveBeenCalled();
    expect(bridge.browserOpenOrNavigate).toHaveBeenCalledTimes(1);
    expect((postedResult().result as { notice?: string }).notice).toMatch(
      /the session couldn't be bound to this Mac/,
    );
  });

  it("runs a first action embedded when the session is rebound while its host is looked up", async () => {
    const session = "conv_offer_rebound";
    const { bridge, macChrome } = installMacChrome(null);
    const server = unboundServer();
    getSessionSlim.mockImplementation(async (id: string) => {
      // Another Mac takes the session, then this one again: a new binding either way.
      server.bind("mac-other");
      server.bind(DEVICE);
      return { id, hostId: null, parentSessionId: null };
    });
    await runAction(macEvent("navigate", { url: "https://example.com" }, null, "baction_rebound"), {
      source: session,
    });
    expect(server.promotions).toEqual([
      { claim_token: "tok_embedded", device_id: DEVICE, generation: "gen_1" },
    ]);
    expect(macChrome.agent).not.toHaveBeenCalled();
    expect(bridge.browserOpenOrNavigate).toHaveBeenCalledTimes(1);
    expect((postedResult().result as { notice?: string }).notice).toMatch(
      /isn't set to run on this desktop's Mac Chrome now/,
    );
  });

  it("runs an allowed first action embedded when the bind fails", async () => {
    const session = "conv_offer_bind_fails";
    const { bridge, macChrome } = installMacChrome(null);
    const server = unboundServer({ putStatus: 500 });
    await runAction(macEvent("navigate", { url: "https://example.com" }, null, "baction_500"), {
      source: session,
    });
    expect(server.promotions).toEqual([]);
    expect(macChrome.agent).not.toHaveBeenCalled();
    expect(bridge.browserOpenOrNavigate).toHaveBeenCalledTimes(1);
    expect(postedResult().claim_token).toBe("tok_embedded");
  });

  it("doesn't say the dialog is open when the user allowed it but binding is slow", async () => {
    const session = "conv_offer_slow_bind";
    const { macChrome } = installMacChrome(null);
    const realNow = Date.now;
    unboundServer({ putHangs: true });
    macChrome.consent.mockImplementation(async (_session: string, op: string) => {
      if (op === "get") return null;
      // Allowed at once; the bind then hangs (a 429 retrying, say) until the time is nearly out.
      const late = realNow() + 27_000;
      Date.now = () => late;
      return true;
    });
    try {
      await runAction(
        macEvent("navigate", { url: "https://example.com" }, null, "baction_slow_bind"),
        { source: session },
      );
    } finally {
      Date.now = realNow;
    }
    expect(macChrome.agent).not.toHaveBeenCalled();
    const { result } = postedResult() as { result: { error?: string; notice?: string } };
    expect(result.error).not.toBe(MAC_CHROME_CONSENT_PENDING_ERROR);
    expect(result.notice).toMatch(/binding the session to this Mac took too long/);
  });

  it("binds on the next action after an Allow the dialog's own timeout missed", async () => {
    const session = "conv_offer_late_allow";
    let saved: boolean | null = null;
    const { bridge, macChrome } = installMacChrome(
      null,
      { ok: true },
      {
        consent: vi.fn(async (_session: string, op: string) => {
          if (op === "get") return saved;
          // Main's ask gives up unanswered after a minute; the user's Allow then comes and is saved.
          queueMicrotask(() => {
            saved = true;
          });
          return false;
        }),
      },
    );
    const server = unboundServer();
    await runAction(macEvent("navigate", { url: "https://example.com" }, null, "baction_late_1"), {
      source: session,
    });
    expect(macChrome.agent).not.toHaveBeenCalled();
    expect(bridge.browserOpenOrNavigate).toHaveBeenCalledTimes(1);
    expect(saved).toBe(true);

    authenticatedFetch.mockClear();
    emitBrowserActionRequest(macEvent("snapshot", {}, null, "baction_late_2"), session);
    await vi.waitFor(() =>
      expect(
        authenticatedFetch.mock.calls.some((c) => String(c[0]).includes("/action_result/")),
      ).toBe(true),
    );
    // Not asked again: the saved Allow binds it, and the action runs on the Mac.
    expect(macChrome.consent.mock.calls.filter((c) => c[1] === "ask")).toHaveLength(1);
    expect(bindingPuts()).toEqual([{ device_id: DEVICE }]);
    expect(server.promotions).toHaveLength(1);
    expect(macChrome.agent).toHaveBeenCalled();
  });

  it("binds a session whose Allow came while this window was reloading", async () => {
    // A fresh page: main saved the answer to the dialog the page before it showed.
    const session = "conv_offer_reloaded";
    const { bridge, macChrome } = installMacChrome(true);
    const server = unboundServer();
    await runAction(macEvent("navigate", { url: "https://example.com" }, null, "baction_reload"), {
      source: session,
    });
    expect(macChrome.consent).not.toHaveBeenCalledWith(session, "ask");
    expect(bindingPuts()).toEqual([{ device_id: DEVICE }]);
    expect(server.promotions).toHaveLength(1);
    expect(macChrome.agent).toHaveBeenCalled();
    expect(bridge.browserOpenOrNavigate).not.toHaveBeenCalled();
  });

  it("asks once, and runs once, with two windows on an unbound session's action", async () => {
    const session = "conv_offer_two_windows";
    const { bridge, macChrome } = installMacChrome(null);
    unboundServer();
    let claims = 0;
    const serve = authenticatedFetch.getMockImplementation()!;
    authenticatedFetch.mockImplementation(async (url: string, init?: unknown) => {
      if (url.includes("/action_claim/")) {
        claims += 1;
        // The server's check-and-set: one lease.
        return claims === 1
          ? jsonResponse({ claimed: true, claim_token: "tok_embedded" })
          : jsonResponse({ claimed: false });
      }
      return serve(url, init);
    });
    renderRelay(CONV);
    await runAction(macEvent("navigate", { url: "https://example.com" }, null, "baction_two"), {
      source: session,
    });
    await new Promise((resolve) => {
      setTimeout(resolve, 20);
    });
    expect(claims).toBe(2);
    expect(macChrome.consent.mock.calls.filter((c) => c[1] === "ask")).toHaveLength(1);
    expect(macChrome.agent).toHaveBeenCalledTimes(1);
    expect(bridge.browserOpenOrNavigate).not.toHaveBeenCalled();
  });

  it("tells the agent an unbound session's dialog is still open, and runs it nowhere", async () => {
    const session = "conv_offer_pending";
    const { bridge, macChrome } = installMacChrome(null);
    const realNow = Date.now;
    let answer!: (allowed: boolean) => void;
    macChrome.consent.mockImplementation((_session: string, op: string) => {
      // The dialog is up and nobody answers; by the ask, the agent's time is nearly out.
      if (op === "get") {
        const late = realNow() + 27_000;
        Date.now = () => late;
        return Promise.resolve(null);
      }
      return new Promise((resolve) => {
        answer = resolve;
      });
    });
    const server = unboundServer();
    try {
      await runAction(
        macEvent("navigate", { url: "https://example.com" }, null, "baction_pending"),
        { source: session },
      );
    } finally {
      Date.now = realNow;
    }
    expect(macChrome.agent).not.toHaveBeenCalled();
    expect(bridge.browserOpenOrNavigate).not.toHaveBeenCalled();
    expect(postedResult()).toEqual({
      result: { ok: false, error: MAC_CHROME_CONSENT_PENDING_ERROR },
      claim_token: "tok_embedded",
    });
    // The user answers later: the session is bound for its next action, and this one, already
    // answered, doesn't run.
    answer(true);
    await vi.waitFor(() => expect(server.binding?.device).toBe(DEVICE));
    expect(server.promotions).toEqual([]);
    expect(macChrome.agent).not.toHaveBeenCalled();
    expect(bridge.browserOpenOrNavigate).not.toHaveBeenCalled();
  });

  it("doesn't ask in a window that lost an unbound session's action", async () => {
    const { bridge, macChrome } = installMacChrome(null);
    authenticatedFetch.mockResolvedValue(jsonResponse({ claimed: false }));
    await runAction(macEvent("navigate", { url: "https://example.com" }, null, "baction_lost"), {
      source: "conv_offer_lost",
      expectResult: false,
    });
    await new Promise((resolve) => {
      setTimeout(resolve, 20);
    });
    expect(macChrome.consent).not.toHaveBeenCalledWith("conv_offer_lost", "ask");
    expect(macChrome.agent).not.toHaveBeenCalled();
    expect(bridge.browserOpenOrNavigate).not.toHaveBeenCalled();
  });

  it("doesn't offer a session the user doesn't own, or one already bound elsewhere", async () => {
    for (const [session, binding] of [
      ["conv_offer_not_owner", jsonResponse({ detail: "forbidden" }, false)],
      ["conv_offer_elsewhere", jsonResponse({ device_id: "mac-other" })],
    ] as const) {
      authenticatedFetch.mockReset();
      const { macChrome } = installMacChrome(null);
      authenticatedFetch.mockImplementation(async (url: string, init?: { method?: string }) => {
        if (url.includes("/action_claim/")) return WON;
        if (url.endsWith("/chrome_browser/desktop") && !init?.method) return binding;
        return jsonResponse({ resolved: true });
      });
      // oxlint-disable-next-line no-await-in-loop -- one session per case
      await runAction(
        macEvent("navigate", { url: "https://example.com" }, null, `baction_${session}`),
        {
          source: session,
        },
      );
      // oxlint-disable-next-line no-await-in-loop -- the offer runs after the result
      await vi.waitFor(() =>
        expect(authenticatedFetch.mock.calls.some((c) => String(c[0]).endsWith("/desktop"))).toBe(
          true,
        ),
      );
      expect(macChrome.consent).not.toHaveBeenCalledWith(session, "ask");
      expect(
        authenticatedFetch.mock.calls.some((c) => (c[1] as { method?: string })?.method === "PUT"),
      ).toBe(false);
    }
  });

  it("leaves an action the runner didn't mark eligible to the embedded browser", async () => {
    const { bridge, macChrome } = installMacChrome(true);
    authenticatedFetch
      .mockResolvedValueOnce(WON)
      .mockResolvedValue(jsonResponse({ resolved: true }));
    await runAction({
      ...actionEvent("navigate", { url: "https://example.com" }),
      boundDevice: DEVICE,
    });
    expect(claimBodies()).toEqual([null]);
    expect(macChrome.consent).not.toHaveBeenCalled();
    expect(macChrome.agent).not.toHaveBeenCalled();
    expect(bridge.browserOpenOrNavigate).toHaveBeenCalled();
  });

  it("passes browser_tabs and other actions' results through from the Mac's Chrome", async () => {
    const { macChrome } = installMacChrome(true, {
      ok: true,
      data: {
        tabs: [{ tab_id: "T1", url: "https://a.example/", title: "A", current: true }],
        current_tab_id: "T1",
      },
    });
    // A session started with the advanced browser tools, which browser_tabs is one of.
    getSessionSlim.mockImplementation(async (id: string) => ({
      id,
      hostId: null,
      parentSessionId: null,
      labels: { "omnigent.browser_agent_tools": "on" },
    }));
    authenticatedFetch
      .mockResolvedValueOnce(WON)
      .mockResolvedValue(jsonResponse({ resolved: true }));
    await runAction(macEvent("tabs", { action: "list" }, DEVICE), {
      source: "conv_tabs_advanced",
    });
    expect(macChrome.agent).toHaveBeenCalledWith(
      expect.objectContaining({ op: "tabs", params: { action: "list" } }),
    );
    expect(postedResult().result).toEqual({
      ok: true,
      data: {
        tabs: [{ tab_id: "T1", url: "https://a.example/", title: "A", current: true }],
        current_tab_id: "T1",
      },
    });
  });

  it.each([
    { action: "hover", args: { ref: 1 }, answer: '{"ok":true}', expected: { ok: true } },
    {
      action: "scroll",
      args: { direction: "down" },
      answer: '{"ok":true,"scroll_y":40,"at_end":false}',
      expected: { ok: true, data: { scroll_y: 40, at_end: false } },
    },
  ])(
    "shapes $action's result as the embedded browser does",
    async ({ action, args, answer, expected }) => {
      const { macChrome } = installMacChrome(true, { ok: true, result: answer });
      getSessionSlim.mockImplementation(async (id: string) => ({
        id,
        hostId: null,
        parentSessionId: null,
        labels: { "omnigent.browser_agent_tools": "on" },
      }));
      authenticatedFetch
        .mockResolvedValueOnce(WON)
        .mockResolvedValue(jsonResponse({ resolved: true }));
      await runAction(macEvent(action, args, DEVICE, `baction_shape_${action}`), {
        source: `conv_shape_${action}`,
      });
      expect(macChrome.agent).toHaveBeenCalledWith(
        expect.objectContaining({ op: "perform", action }),
      );
      expect(postedResult().result).toEqual(expected);
    },
  );

  it("sends the lease and the user with each call, and tells listeners first", async () => {
    const { macChrome } = installMacChrome(true);
    const heard: string[] = [];
    const stop = onMacChromeAction((session, action) => heard.push(`${session}:${action}`));
    authenticatedFetch
      .mockResolvedValueOnce(WON)
      .mockResolvedValue(jsonResponse({ resolved: true }));
    await runAction(macEvent("navigate", { url: "https://example.com" }, DEVICE, "baction_lease"));
    stop();
    expect(macChrome.agent).toHaveBeenCalledWith(
      expect.objectContaining({
        actionId: "baction_lease",
        claimToken: "tok_1",
        userId: "ada@example.com",
        step: 1,
      }),
    );
    expect(heard).toEqual([`${CONV}:navigate`]);
  });

  it("doesn't run an action whose time ran out while the user answered", async () => {
    const { macChrome } = installMacChrome(null);
    const realNow = Date.now;
    macChrome.consent.mockImplementation(async (_session: string, op: string) => {
      if (op !== "ask") return null;
      // The user took a minute to answer.
      const answeredAt = realNow() + 60_000;
      Date.now = () => answeredAt;
      return true;
    });
    try {
      authenticatedFetch
        .mockResolvedValueOnce(WON)
        .mockResolvedValue(jsonResponse({ resolved: true }));
      await runAction(macEvent("navigate", { url: "https://example.com" }, DEVICE, "baction_late"));
    } finally {
      Date.now = realNow;
    }
    expect(macChrome.agent).not.toHaveBeenCalled();
    expect(postedResult().result).toEqual({ ok: false, error: AGENT_ACTION_EXPIRED_ERROR });
  });

  it("holds the Mac's Chrome to the window's advanced-tools switch, as the embedded browser is", async () => {
    // A session started with the advanced tools, so only the window's switch can refuse it.
    writeBrowserAgentToolsEnabled(false);
    const { macChrome } = installMacChrome(true);
    getSessionSlim.mockImplementation(async (id: string) => ({
      id,
      hostId: null,
      parentSessionId: null,
      labels: { "omnigent.browser_agent_tools": "on" },
    }));
    authenticatedFetch
      .mockResolvedValueOnce(WON)
      .mockResolvedValue(jsonResponse({ resolved: true }));
    await runAction(macEvent("hover", { ref: 1 }, DEVICE, "baction_switch_off"), {
      source: "conv_switch_off_at_start",
    });
    expect(macChrome.agent).not.toHaveBeenCalled();
    const { result } = postedResult() as { result: { ok: boolean; error?: string } };
    expect(result.ok).toBe(false);
    expect(result.error).toContain("browser_hover is turned off");
  });

  it("runs no advanced action on the Mac's Chrome when the switch goes off during its tools lookup", async () => {
    writeBrowserAgentToolsEnabled(true);
    const { macChrome } = installMacChrome(true);
    authenticatedFetch
      .mockResolvedValueOnce(WON)
      .mockResolvedValue(jsonResponse({ resolved: true }));
    const answers: ((source: unknown) => void)[] = [];
    getSessionSlim.mockImplementation(
      () =>
        new Promise((r) => {
          answers.push(r);
        }),
    );
    // A session of its own, so neither its tools label nor its host is cached yet.
    const session = "conv_switched_off";
    renderRelay();
    emitBrowserActionRequest(macEvent("press_key", { key: "Enter" }, DEVICE), session);
    await vi.waitFor(() => expect(answers.length).toBeGreaterThan(0));
    writeBrowserAgentToolsEnabled(false);
    for (const answer of answers.splice(0)) {
      answer({
        id: session,
        hostId: null,
        parentSessionId: null,
        labels: { "omnigent.browser_agent_tools": "on" },
      });
    }
    await vi.waitFor(() => expect(postedResult().result).toMatchObject({ ok: false }));
    expect((postedResult().result as { error: string }).error).toContain(
      "browser_press_key is turned off",
    );
    expect(macChrome.agent).not.toHaveBeenCalled();
  });

  it("runs the action in the embedded browser when Chrome can't run on this Mac", async () => {
    const { bridge, macChrome } = installMacChrome(true, {
      ok: false,
      error: "Google Chrome is not installed",
      unavailable: true,
    });
    authenticatedFetch
      .mockResolvedValueOnce(WON)
      .mockResolvedValue(jsonResponse({ resolved: true }));
    const fallbacks: [string, string][] = [];
    const unsubscribe = onEmbeddedFallback((session, action) => fallbacks.push([session, action]));
    await runAction(
      macEvent("navigate", { url: "https://example.com" }, DEVICE, "baction_nochrome"),
    );
    unsubscribe();
    expect(macChrome.agent).toHaveBeenCalled();
    expect(bridge.browserOpenOrNavigate).toHaveBeenCalled();
    expect(postedResult()).toEqual({
      result: {
        ok: true,
        data: { final_url: "https://example.com" },
        // The agent hears why the Mac's Chrome didn't run it.
        notice:
          "Ran in the desktop's embedded browser, not this session's Mac Chrome: Google Chrome is not installed",
      },
      claim_token: "tok_1",
    });
    expect(fallbacks).toEqual([[expect.any(String), "navigate"]]);
  });

  it("shows another desktop's action that this window runs embedded, as the relay decides", async () => {
    const { bridge, macChrome } = installMacChrome(true);
    authenticatedFetch
      .mockResolvedValueOnce(jsonResponse({ claimed: true, claim_token: "tok_embedded" }))
      .mockResolvedValue(jsonResponse({ resolved: true }));
    const fallbacks: string[] = [];
    const unsubscribe = onEmbeddedFallback((_session, action) => fallbacks.push(action));
    await runAction(macEvent("navigate", { url: "https://example.com" }, "other-device"));
    unsubscribe();
    expect(claimBodies()).toEqual([null]);
    expect(macChrome.agent).not.toHaveBeenCalled();
    expect(bridge.browserOpenOrNavigate).toHaveBeenCalled();
    expect(fallbacks).toEqual(["navigate"]);
  });

  it("offers nothing once the user said no, or where Chrome can't run", async () => {
    for (const [session, consent, available] of [
      ["conv_offer_answered_no", false, true],
      ["conv_offer_no_chrome", null, false],
      ["conv_offer_allowed_no_chrome", true, false],
    ] as const) {
      authenticatedFetch.mockReset();
      const { macChrome } = installMacChrome(
        consent,
        { ok: true },
        { available: vi.fn().mockResolvedValue({ ok: available, reason: "chrome_not_installed" }) },
      );
      authenticatedFetch.mockImplementation(async (url: string, init?: { method?: string }) => {
        if (url.includes("/action_claim/")) return WON;
        if (url.endsWith("/chrome_browser/desktop") && !init?.method) {
          return jsonResponse({ device_id: null });
        }
        return jsonResponse({ resolved: true });
      });
      // oxlint-disable-next-line no-await-in-loop -- one session per case
      await runAction(
        macEvent("navigate", { url: "https://example.com" }, null, `baction_${session}`),
        {
          source: session,
        },
      );
      // oxlint-disable-next-line no-await-in-loop -- the offer would run after the result
      await new Promise((resolve) => {
        setTimeout(resolve, 20);
      });
      expect(macChrome.consent).not.toHaveBeenCalledWith(session, "ask");
      expect(
        authenticatedFetch.mock.calls.some((c) => (c[1] as { method?: string })?.method === "PUT"),
      ).toBe(false);
    }
  });
});
