// Guards the Chrome browser tab on the desktop's own Mac Chrome: when the pane switches to it
// and back, what it shows on other devices, and the ⋯ menu run on the desktop. The binding
// decision, the session's agent record and the MessagePort transport are the real modules;
// the fakes are the server (its attach WebSocket and HTTP routes), the desktop bridge, and
// Electron main's end of each viewer port.

import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { settingsRouteTable } from "@/test/settingsPageRoutes";
import { ChromeBrowserPane } from "./ChromeBrowserPane";
import { resetChromeBrowser } from "./chromeBrowserSetupApi";
import type * as SetupApiModule from "./chromeBrowserSetupApi";
import type { MacChromeViewerBridge } from "@/lib/macChrome";
import {
  macChromeRevoked,
  noteEmbeddedFallback,
  noteMacChromeRevoked,
  notifyMacChromeAction,
} from "@/lib/macChrome";
import { forgetAgentUsesThisMacChrome } from "./macChromeAgentSessions";
import { setSessionHost } from "@/lib/sessionHost";

/** The server's attach WebSocket: what the pane sent, and what it hears. */
const { FakeSocket } = vi.hoisted(() => {
  class Socket {
    static readonly OPEN = 1;
    static server: Socket[] = [];
    readyState = 1;
    binaryType = "blob";
    sent: Record<string, unknown>[] = [];
    private listeners = new Map<string, ((event: unknown) => void)[]>();

    constructor() {
      Socket.server.push(this);
    }

    addEventListener(type: string, listener: (event: unknown) => void) {
      this.listeners.set(type, [...(this.listeners.get(type) ?? []), listener]);
    }

    send(data: string) {
      this.sent.push(JSON.parse(data));
    }

    close() {
      this.readyState = 3;
    }

    json(message: unknown) {
      for (const listener of this.listeners.get("message") ?? []) {
        listener({ data: JSON.stringify(message) });
      }
    }

    drop(code: number, reason = "") {
      this.readyState = 3;
      for (const listener of this.listeners.get("close") ?? []) listener({ code, reason });
    }
  }
  return { FakeSocket: Socket };
});

vi.mock("@/lib/CapabilitiesContext", () => ({
  useServerInfo: () => ({ chrome_browser_profile_setup: true }),
}));
vi.mock("@/hooks/useSessionLabel", () => ({ useSessionLabel: () => null }));
vi.mock("@/lib/openLinkInApp", () => ({ openLinkOutsideChromeBrowser: () => true }));
// This computer's host, as the desktop shell names it.
let desktopHost: string | null = null;
vi.mock("@/lib/desktopHostId", () => ({ useDesktopHostId: () => desktopHost }));
vi.mock("./chromeBrowserSetupApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SetupApiModule>()),
  resetChromeBrowser: vi.fn(),
  chromeBrowserMenuOptions: vi.fn(async () => ({ signIn: false, copySignIns: false })),
}));

const THIS_MAC = "mac-this";
const BINDING = "/v1/sessions/conv_1/resources/chrome_browser/desktop";
const PORT_MESSAGE = "omnigent:mac-chrome-viewer-port";
const STATE = {
  type: "state",
  url: "https://example.com/",
  title: "Home",
  can_go_back: false,
  can_go_forward: false,
  loading: false,
  tab_id: "t1",
  tabs: [{ id: "t1", title: "Home", url: "https://example.com/" }],
};

function frame(seq: number): ArrayBuffer {
  const header = new TextEncoder().encode(JSON.stringify({ seq, width: 1280, height: 800 }));
  const bytes = new Uint8Array(4 + header.length + 2);
  new DataView(bytes.buffer).setUint32(0, header.length);
  bytes.set(header, 4);
  return bytes.buffer;
}

/** Electron main's end of one viewer port: what the pane sent it, and whether the pane closed it. */
class FakeViewer {
  sent: Record<string, unknown>[] = [];
  closedByPane = false;
  readonly main: MessagePort;

  constructor(main: MessagePort) {
    this.main = main;
    main.addEventListener("message", (event) => {
      if (typeof event.data === "string") this.sent.push(JSON.parse(event.data));
    });
    main.addEventListener("close", () => {
      this.closedByPane = true;
    });
    main.start();
  }

  json(message: unknown) {
    this.main.postMessage(JSON.stringify(message));
  }

  frame(seq: number) {
    this.main.postMessage(frame(seq));
  }

  /** Main closes the view with `code`, as when Chrome exits or the sign-in window opens. */
  close(code: number, reason = "") {
    this.main.postMessage({ macChromeClose: true, code, reason });
    this.main.close();
  }
}

/** The binding route's state: the session's device, a status to fail reads with, and the writes. */
const server = {
  device: null as string | null,
  readStatus: 200,
  reads: 0,
  puts: [] as (string | null)[],
};
let network = settingsRouteTable([]);
let viewers: FakeViewer[] = [];
let bridge: MacChromeViewerBridge;
let consent: ReturnType<typeof vi.fn<MacChromeViewerBridge["consent"]>>;
let available: ReturnType<typeof vi.fn<() => Promise<{ ok: boolean; reason?: string }>>>;

async function serverFetch(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
  const request = input instanceof Request ? input : null;
  const url = new URL(request?.url ?? String(input), window.location.href);
  const conditional = url.pathname === `${BINDING}/bind_if_unbound`;
  if (url.pathname !== BINDING && !conditional) return network.fetch(input, init);
  if (conditional || (init?.method ?? request?.method ?? "GET") === "PUT") {
    const body = init?.body ?? (request ? await request.text() : "{}");
    const device = (JSON.parse(String(body)) as { device_id: string | null }).device_id;
    if (conditional && server.device !== null && server.device !== device) {
      return new Response("{}", { status: 409 });
    }
    server.device = device;
    server.puts.push(server.device);
    return new Response(JSON.stringify({ device_id: device, generation: "g1" }), {
      status: 200,
    });
  }
  server.reads += 1;
  if (server.readStatus !== 200) return new Response("{}", { status: server.readStatus });
  return new Response(JSON.stringify({ device_id: server.device }), { status: 200 });
}

/** Electron main's attach: it answers, then hands the page its port, as the preload re-posts it. */
let attachReply: () => { status: string; attachId?: string } = () => ({ status: "ok" });
let attachCount = 0;
// How long main takes to hand over the port after it answers.
let portDelayMs = 0;
function attachViewer() {
  attachCount += 1;
  const reply = attachReply();
  if (reply.status !== "ok") return Promise.resolve(reply);
  const attachId = `a${attachCount}`;
  setTimeout(() => {
    const { port1: page, port2: main } = new MessageChannel();
    viewers.push(new FakeViewer(main));
    window.dispatchEvent(
      new MessageEvent("message", {
        source: window,
        data: { type: PORT_MESSAGE, attachId },
        ports: [page],
      }),
    );
  }, portDelayMs);
  return Promise.resolve({ status: "ok", attachId });
}

const viewerCount = (count: number) =>
  vi.waitFor(() => expect(viewers).toHaveLength(count), { timeout: 5_000 });

async function goLive(target: InstanceType<typeof FakeSocket> | FakeViewer, state = STATE) {
  await act(async () => {
    target.json({ type: "ready", read_only: false, tab_controls: true, tab_requests: true });
    target.json(state);
    target.json({ type: "profile", status: "ready" });
  });
  await screen.findByRole("textbox", { name: "Address bar" });
  // A blank page leaves the address bar empty.
  const shown = state.url === "about:blank" ? "" : state.url;
  await vi.waitFor(() =>
    expect(screen.getByRole("textbox", { name: "Address bar" })).toHaveValue(shown),
  );
}

/** Mount the pane and have the host say it has no Chrome. */
async function hostHasNoChrome(code = 4404) {
  render(<ChromeBrowserPane conversationId="conv_1" />);
  await act(async () => FakeSocket.server[0].drop(code));
}

async function openMenu() {
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "Browser menu" }));
  return user;
}

beforeEach(() => {
  forgetAgentUsesThisMacChrome("conv_1");
  noteMacChromeRevoked("conv_1", false);
  desktopHost = null;
  setSessionHost("conv_1", null);
  FakeSocket.server = [];
  viewers = [];
  attachCount = 0;
  portDelayMs = 0;
  attachReply = () => ({ status: "ok" });
  Object.assign(server, { device: null, readStatus: 200, reads: 0, puts: [] });
  vi.stubGlobal("WebSocket", FakeSocket);
  network = settingsRouteTable([
    {
      url: "/v1/chrome_browser/profile_setup",
      body: { deployment: { copy_sign_in_domains: ["example.com"] } },
    },
  ]);
  vi.stubGlobal("fetch", serverFetch);
  const reply = (body: Record<string, unknown>) => vi.fn(async () => body);
  consent = vi.fn(async (): Promise<boolean | null> => true);
  available = vi.fn(async () => ({ ok: true }));
  bridge = {
    version: 1,
    deviceId: async () => THIS_MAC,
    available,
    consent,
    agent: vi.fn(),
    attachViewer: vi.fn(attachViewer),
    signInStatus: reply({ status: "idle" }),
    signIn: reply({ status: "started", close_when_done: true }),
    cancelSignIn: reply({ status: "ok" }),
    previewCopySignIns: vi.fn(async (domains: string[]) => ({
      status: "ok",
      domains,
      source_profile: "Work",
    })),
    copySignIns: reply({ status: "ok" }),
    resetBrowser: reply({ status: "ok" }),
    openOktaVerify: vi.fn(async () => ({ status: "opened" })),
    copyAllSites: true,
  } as MacChromeViewerBridge;
  // The agent part of the bridge beside the viewer part, as the preload exposes them.
  vi.stubGlobal("omnigentDesktop", { kind: "electron", macChrome: bridge });
  vi.stubGlobal(
    "createImageBitmap",
    vi.fn(async () => ({ width: 1280, height: 800, close: vi.fn() })),
  );
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue({
    drawImage: vi.fn(),
  } as unknown as CanvasRenderingContext2D);
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  for (const viewer of viewers) viewer.main.close();
});

describe("ChromeBrowserPane on the desktop's Mac Chrome", () => {
  it("shows this Mac's Chrome once the host says it has none, binding the session here", async () => {
    await hostHasNoChrome();
    await viewerCount(1);
    expect(server.puts).toEqual([THIS_MAC]);
    await goLive(viewers[0]);
    expect(screen.getByText("This Mac")).toBeInTheDocument();
    viewers[0].frame(1);
    await vi.waitFor(() => expect(viewers[0].sent).toContainEqual({ type: "frame_ack", seq: 1 }));
    // The host's Chrome isn't dialed again.
    expect(FakeSocket.server).toHaveLength(1);
  });

  it("keeps a session with a host Chrome on the host, without reading the binding", async () => {
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive(FakeSocket.server[0]);
    expect(server.reads).toBe(0);
    expect(attachCount).toBe(0);
    expect(screen.queryByText("This Mac")).not.toBeInTheDocument();
  });

  it("moves to this Mac's Chrome once the agent acts there, though the host has a Chrome", async () => {
    server.device = THIS_MAC;
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive(FakeSocket.server[0]);
    // Another session's agent changes nothing here.
    await act(async () => notifyMacChromeAction("conv_2", "navigate"));
    expect(attachCount).toBe(0);
    await act(async () => notifyMacChromeAction("conv_1", "click"));
    expect(FakeSocket.server[0].readyState).toBe(3);
    await viewerCount(1);
    await goLive(viewers[0]);
    expect(screen.getByText("This Mac")).toBeInTheDocument();
  });

  it("goes back to the host's Chrome once the agent's use of this Mac is stopped", async () => {
    server.device = THIS_MAC;
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive(FakeSocket.server[0]);
    await act(async () => notifyMacChromeAction("conv_1", "navigate"));
    await viewerCount(1);
    await goLive(viewers[0]);
    const user = await openMenu();
    await user.click(
      await screen.findByRole("menuitem", { name: "Stop this session's agent using this Chrome" }),
    );
    // Without a remount: the Mac's view closes and the host's opens again.
    await vi.waitFor(() => expect(viewers[0].closedByPane).toBe(true));
    expect(FakeSocket.server).toHaveLength(2);
    await goLive(FakeSocket.server[1]);
    expect(screen.queryByText("This Mac")).not.toBeInTheDocument();
  });

  it("goes back to the host's Chrome when the agent's action ran embedded after all", async () => {
    server.device = THIS_MAC;
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive(FakeSocket.server[0]);
    await act(async () => notifyMacChromeAction("conv_1", "navigate"));
    await viewerCount(1);
    await act(async () => noteEmbeddedFallback("conv_1", "navigate"));
    await vi.waitFor(() => expect(viewers[0].closedByPane).toBe(true));
    expect(FakeSocket.server).toHaveLength(2);
  });

  it("goes back to the host's Chrome when Chrome can't run here any more, after following the agent", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    server.device = THIS_MAC;
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive(FakeSocket.server[0]);
    await act(async () => notifyMacChromeAction("conv_1", "navigate"));
    await viewerCount(1);
    await goLive(viewers[0]);
    // Chrome goes away on this Mac, and its view drops.
    available.mockResolvedValue({ ok: false, reason: "chrome_not_installed" });
    await act(async () => viewers[0].close(1011, "Mac Chrome exited"));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5_000);
    });
    // Without a remount: the host's Chrome again, not the install card.
    await vi.waitFor(() => expect(FakeSocket.server).toHaveLength(2));
    await goLive(FakeSocket.server[1]);
    expect(
      screen.queryByText("Google Chrome isn't installed on this Mac."),
    ).not.toBeInTheDocument();
    expect(attachCount).toBe(1);
  });

  it("shows the agent's Mac Chrome at once on the next attach, while the binding says so", async () => {
    server.device = THIS_MAC;
    await act(async () => notifyMacChromeAction("conv_1", "navigate"));
    const { unmount } = render(<ChromeBrowserPane conversationId="conv_1" />);
    await viewerCount(1);
    expect(FakeSocket.server).toHaveLength(0);
    unmount();
    // Another Mac took it meanwhile: the host is asked first again.
    server.device = "mac-other";
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await vi.waitFor(() => expect(FakeSocket.server).toHaveLength(1));
    expect(attachCount).toBe(1);
  });

  it("looks at the binding again before reattaching, so a Mac that lost it doesn't", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    server.device = THIS_MAC;
    await hostHasNoChrome();
    await viewerCount(1);
    await goLive(viewers[0]);
    // Another Mac takes the session; then this Mac's Chrome exits.
    server.device = "mac-other";
    await act(async () => viewers[0].close(1011, "Mac Chrome exited"));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5_000);
    });
    expect(
      await screen.findByText(/This session's Chrome runs in the Omnigent desktop app on your Mac/),
    ).toBeVisible();
    expect(attachCount).toBe(1);
    expect(screen.getByRole("button", { name: "Use this Mac's Chrome instead" })).toBeVisible();
  });

  it("says when the session runs on another Mac, and moves it here on request", async () => {
    server.device = "mac-other";
    await hostHasNoChrome();
    expect(await screen.findByRole("status")).toHaveTextContent(
      "This session's Chrome runs in the Omnigent desktop app on your Mac.",
    );
    expect(attachCount).toBe(0);
    await userEvent.click(screen.getByRole("button", { name: "Use this Mac's Chrome instead" }));
    await vi.waitFor(() => expect(server.puts).toEqual([THIS_MAC]));
    // The host is asked first again; it still has no Chrome, so this Mac's shows.
    await vi.waitFor(() => expect(FakeSocket.server).toHaveLength(2));
    await act(async () => FakeSocket.server[1].drop(4404));
    await viewerCount(1);
  });

  it("asks the host and the server again when the binding can't be read", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    server.readStatus = 503;
    await hostHasNoChrome();
    expect(await screen.findByText("Reconnecting to the Chrome browser…")).toBeVisible();
    expect(attachCount).toBe(0);
    server.readStatus = 200;
    server.device = THIS_MAC;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_000);
    });
    await vi.waitFor(() => expect(FakeSocket.server.length).toBeGreaterThan(1));
    await act(async () => FakeSocket.server.at(-1)!.drop(4404));
    await viewerCount(1);
  });

  it("points a plain browser to the Mac without offering to move it", async () => {
    vi.stubGlobal("omnigentDesktop", undefined);
    server.device = "mac-other";
    await hostHasNoChrome();
    expect(await screen.findByText(/Open the desktop app there to see it/)).toBeVisible();
    expect(
      screen.queryByRole("button", { name: "Use this Mac's Chrome instead" }),
    ).not.toBeInTheDocument();
    expect(server.puts).toEqual([]);
  });

  it("leaves an offline runner's session on the host's message, without asking", async () => {
    server.device = THIS_MAC;
    await hostHasNoChrome(4503);
    expect(await screen.findByText("This session isn't running right now.")).toBeVisible();
    expect(server.reads).toBe(0);
    expect(attachCount).toBe(0);
  });

  it("says Chrome isn't installed, binds nothing and stops dialing, on a Mac without it", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    available.mockResolvedValue({ ok: false, reason: "chrome_not_installed" });
    await hostHasNoChrome();
    await vi.waitFor(() =>
      expect(screen.getByRole("status")).toHaveTextContent(
        "Google Chrome isn't installed on this Mac.",
      ),
    );
    await act(async () => {
      await vi.advanceTimersByTimeAsync(120_000);
    });
    expect([attachCount, server.puts, FakeSocket.server.length]).toEqual([0, [], 1]);
  });

  it("waits while the sign-in window is open, then attaches again", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    server.device = THIS_MAC;
    await hostHasNoChrome();
    await viewerCount(1);
    await act(async () => viewers[0].close(4409, "Signing in"));
    // Still signing in on the next try: main says so without a port.
    attachReply = () => ({ status: "setting_up" });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_500);
    });
    expect(attachCount).toBe(2);
    expect(viewers).toHaveLength(1);
    attachReply = () => ({ status: "ok" });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_500);
    });
    await viewerCount(2);
    await goLive(viewers[1]);
    // The host's Chrome isn't dialed meanwhile.
    expect(FakeSocket.server).toHaveLength(1);
  });

  it("reopens its page once the sign-in window is cancelled, saying the window is on this Mac", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    server.device = THIS_MAC;
    await hostHasNoChrome();
    await viewerCount(1);
    const page = { ...STATE, url: "https://example.com/page" };
    await goLive(viewers[0], page);
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    await user.click(screen.getByRole("button", { name: "Browser menu" }));
    await user.click(screen.getByRole("menuitem", { name: "Add sign-ins…" }));
    await user.click(await screen.findByText("Sign in in a Chrome window"));
    await user.click(screen.getByRole("button", { name: "Open sign-in window" }));
    expect(bridge.signIn).toHaveBeenCalledWith("https://example.com/page", expect.anything());
    // The sign-in window replaces Chrome, and with it every tab.
    await act(async () => viewers[0].close(4409, "Signing in"));
    expect(
      await screen.findByText("Finish signing in in the Chrome window on this Mac."),
    ).toBeVisible();
    attachReply = () => ({ status: "setting_up" });
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(bridge.cancelSignIn).toHaveBeenCalledOnce();
    attachReply = () => ({ status: "ok" });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_500);
    });
    await viewerCount(2);
    await goLive(viewers[1], { ...STATE, url: "about:blank" });
    await vi.waitFor(() =>
      expect(viewers[1].sent).toContainEqual({ type: "navigate", url: "https://example.com/page" }),
    );
  });

  it("reopens the page after a cancel even when the next view opens late, on a page needing sign-in", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    network.set({
      url: "/v1/chrome_browser/profile_setup",
      body: {
        deployment: {
          setup_start_url: "https://sso.example.com/start",
          needs_setup_patterns: ["https://example\\.com/page.*"],
        },
      },
    });
    server.device = THIS_MAC;
    await hostHasNoChrome();
    await viewerCount(1);
    await goLive(viewers[0], { ...STATE, url: "https://example.com/page" });
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    await user.click(await screen.findByRole("button", { name: "Set up browser" }));
    expect(bridge.signIn).toHaveBeenCalledOnce();
    await act(async () => viewers[0].close(4409, "Signing in"));
    attachReply = () => ({ status: "setting_up" });
    await user.click(await screen.findByRole("button", { name: "Cancel" }));
    // The next view's port comes well after the setting and sign-in status are read.
    attachReply = () => ({ status: "ok" });
    portDelayMs = 1_500;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5_000);
    });
    await viewerCount(2);
    await goLive(viewers[1], { ...STATE, url: "about:blank" });
    await vi.waitFor(() =>
      expect(viewers[1].sent).toContainEqual({ type: "navigate", url: "https://example.com/page" }),
    );
  });

  it("opens the host Chrome's Okta Verify link on this Mac when the session runs here", async () => {
    desktopHost = "host-this-mac";
    setSessionHost("conv_1", "host-this-mac");
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive(FakeSocket.server[0]);
    const link = "com-okta-authenticator:/deviceChallenge?challengeRequest=abc";
    await act(async () => FakeSocket.server[0].json({ type: "okta_verify", url: link }));
    await vi.waitFor(() => expect(bridge.openOktaVerify).toHaveBeenCalledWith(link));
    expect(await screen.findByText("Opening Okta Verify on this Mac…")).toBeVisible();
    // Another app's link isn't Okta Verify's: the pane drops it.
    await act(async () =>
      FakeSocket.server[0].json({ type: "okta_verify", url: "zoommtg://zoom.us/join" }),
    );
    expect(bridge.openOktaVerify).toHaveBeenCalledOnce();
  });

  it("offers the sign-in window when Okta Verify is on another machine, opening nothing", async () => {
    desktopHost = "host-this-mac";
    setSessionHost("conv_1", "host-remote");
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive(FakeSocket.server[0]);
    await act(async () =>
      FakeSocket.server[0].json({
        type: "okta_verify",
        url: "com-okta-authenticator:/deviceChallenge?challengeRequest=abc",
      }),
    );
    expect(
      await screen.findByText("This sign-in wants Okta Verify, which can't open from here."),
    ).toBeVisible();
    expect(screen.getByRole("button", { name: "Sign in" })).toBeVisible();
    expect(bridge.openOktaVerify).not.toHaveBeenCalled();
  });

  it("offers a single Sign in when a page refuses this Chrome profile, until it stops", async () => {
    server.device = THIS_MAC;
    await hostHasNoChrome();
    await viewerCount(1);
    await goLive(viewers[0], { ...STATE, url: "https://example.okta.com/oauth2/v1/authorize?x=1" });
    await act(async () => viewers[0].json({ type: "sign_in_wall", reason: "managed_profile" }));
    expect(await screen.findByText("This site needs a managed work profile.")).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "Sign in" }));
    // The window opens at Chrome's account sign-in, where a work account makes a work profile.
    await vi.waitFor(() =>
      expect(bridge.signIn).toHaveBeenCalledWith("https://accounts.google.com/", expect.anything()),
    );
  });

  it("puts the wall card away once the page stops refusing", async () => {
    server.device = THIS_MAC;
    await hostHasNoChrome();
    await viewerCount(1);
    await goLive(viewers[0], { ...STATE, url: "https://example.okta.com/oauth2/v1/authorize?x=1" });
    await act(async () => viewers[0].json({ type: "sign_in_wall", reason: "managed_profile" }));
    expect(await screen.findByText("This site needs a managed work profile.")).toBeVisible();
    await act(async () => viewers[0].json({ type: "sign_in_wall", reason: null }));
    await vi.waitFor(() =>
      expect(screen.queryByText("This site needs a managed work profile.")).not.toBeInTheDocument(),
    );
  });

  it("forgets the last view's wall card when the next view comes back on the same page", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    server.device = THIS_MAC;
    await hostHasNoChrome();
    await viewerCount(1);
    const okta = { ...STATE, url: "https://example.okta.com/oauth2/v1/authorize?x=1" };
    await goLive(viewers[0], okta);
    await act(async () => viewers[0].json({ type: "sign_in_wall", reason: "managed_profile" }));
    expect(await screen.findByText("This site needs a managed work profile.")).toBeVisible();
    // Signed in meanwhile: the next view starts with no wall, so it tells none.
    await act(async () => viewers[0].close(4409, "Signing in"));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_500);
    });
    await viewerCount(2);
    await goLive(viewers[1], okta);
    expect(screen.queryByText("This site needs a managed work profile.")).not.toBeInTheDocument();
  });

  it("resets the Mac's Chrome from the ⋯ menu, not the host's", async () => {
    server.device = THIS_MAC;
    await hostHasNoChrome();
    await viewerCount(1);
    await goLive(viewers[0]);
    const user = await openMenu();
    await user.click(screen.getByRole("menuitem", { name: "Reset browser…" }));
    expect(
      screen.getByText(/Every session using your Mac's Chrome loses its sign-ins/),
    ).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Reset browser" }));
    expect(vi.mocked(bridge.resetBrowser)).toHaveBeenCalledOnce();
    expect(resetChromeBrowser).not.toHaveBeenCalled();
  });

  it("stops this session's agent using the Mac's Chrome until it's let again from the menu", async () => {
    server.device = THIS_MAC;
    await hostHasNoChrome();
    await viewerCount(1);
    await goLive(viewers[0]);
    let user = await openMenu();
    await user.click(
      await screen.findByRole("menuitem", { name: "Stop this session's agent using this Chrome" }),
    );
    expect(consent).toHaveBeenCalledWith("conv_1", "revoke", undefined);
    expect(
      await screen.findByText(
        "This session's agent can't use your Mac's Chrome until you let it again here.",
      ),
    ).toBeVisible();
    // Its actions are refused at once from now on (useBrowserAgentRelay), until let again.
    expect(macChromeRevoked("conv_1")).toBe(true);
    consent.mockImplementation(async (_session: string, op: string) => op !== "get");
    user = await openMenu();
    await user.click(
      await screen.findByRole("menuitem", { name: "Let this session's agent use this Chrome…" }),
    );
    expect(consent).toHaveBeenCalledWith("conv_1", "ask", { again: true });
    await vi.waitFor(() => expect(macChromeRevoked("conv_1")).toBe(false));
  });

  it("says so when asking again is turned down, as within a moment of a Don't Allow", async () => {
    consent.mockImplementation(async () => false);
    server.device = THIS_MAC;
    await hostHasNoChrome();
    await viewerCount(1);
    await goLive(viewers[0]);
    const user = await openMenu();
    expect(
      screen.queryByRole("menuitem", { name: "Stop this session's agent using this Chrome" }),
    ).not.toBeInTheDocument();
    await user.click(
      await screen.findByRole("menuitem", { name: "Let this session's agent use this Chrome…" }),
    );
    expect(
      await screen.findByText(
        "This session's agent still can't use your Mac's Chrome. Try again in a moment.",
      ),
    ).toBeVisible();
  });

  it("offers the server's sites to copy from the user's Chrome", async () => {
    server.device = THIS_MAC;
    await hostHasNoChrome();
    await viewerCount(1);
    await goLive(viewers[0]);
    const user = await openMenu();
    await user.click(screen.getByRole("menuitem", { name: "Add sign-ins…" }));
    await vi.waitFor(() =>
      expect(vi.mocked(bridge.previewCopySignIns)).toHaveBeenCalledWith(
        ["example.com"],
        expect.objectContaining({ userId: expect.any(String) }),
      ),
    );
    // Every site by default; the server's own list once the user picks sites.
    expect(await screen.findByRole("radio", { name: "All sites" })).toBeChecked();
    await user.click(screen.getByRole("radio", { name: "Only the sites I choose" }));
    expect(await screen.findByText(/Filled in from this server's sign-in setting/)).toBeVisible();
  });

  it("offers Retry when the Mac's Chrome sends no picture", async () => {
    server.device = THIS_MAC;
    await hostHasNoChrome();
    await viewerCount(1);
    await goLive(viewers[0]);
    expect(
      await screen.findByText(
        "Waiting for your Mac's Chrome to show the page…",
        {},
        { timeout: 4_000 },
      ),
    ).toBeVisible();
  });

  it("offers a sign-in on a page the server's setting says needs one", async () => {
    network.set({
      url: "/v1/chrome_browser/profile_setup",
      body: {
        deployment: {
          setup_start_url: "https://sso.example.com/start",
          needs_setup_patterns: ["https://example\\.com/.*"],
        },
      },
    });
    server.device = THIS_MAC;
    await hostHasNoChrome();
    await viewerCount(1);
    await goLive(viewers[0]);
    expect(await screen.findByRole("button", { name: "Set up browser" })).toBeVisible();
    // The next page doesn't match, so the card goes.
    await act(async () =>
      viewers[0].json({ ...STATE, url: "https://other.example.org/", tab_id: "t1" }),
    );
    await vi.waitFor(() =>
      expect(screen.queryByRole("button", { name: "Set up browser" })).not.toBeInTheDocument(),
    );
  });
});
