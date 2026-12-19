// The Chrome browser tab on the desktop's own Mac Chrome: when the pane switches to it,
// what it shows on other devices, and the ⋯ menu run on the desktop. The server attach
// and the Mac's viewer port are fakes with the same WebSocket shape.

import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { settingsRouteTable } from "@/test/settingsPageRoutes";
import { ChromeBrowserPane } from "./ChromeBrowserPane";
import { resetChromeBrowser } from "./chromeBrowserSetupApi";
import {
  chooseMacChrome,
  type MacChromeChoice,
  sessionBoundToThisMac,
  takeOverOnThisMac,
} from "./macChromeChoice";
import type * as SetupApiModule from "./chromeBrowserSetupApi";
import type * as LocalSocketModule from "./macChromeLocalSocket";
import type { MacChromeViewerBridge } from "@/lib/macChrome";
import { noteEmbeddedFallback, notifyMacChromeAction } from "@/lib/macChrome";
import { forgetAgentUsesThisMacChrome } from "./macChromeAgentSessions";

/** A server attach or a Mac viewer port: what the pane sent, and what it hears. */
const { FakeSocket } = vi.hoisted(() => {
  class Socket {
    static readonly OPEN = 1;
    static server: Socket[] = [];
    static mac: Socket[] = [];
    readyState = 1;
    binaryType = "blob";
    sent: Record<string, unknown>[] = [];
    private listeners = new Map<string, ((event: unknown) => void)[]>();

    addEventListener(type: string, listener: (event: unknown) => void) {
      this.listeners.set(type, [...(this.listeners.get(type) ?? []), listener]);
    }

    send(data: string) {
      this.sent.push(JSON.parse(data));
    }

    close() {
      this.readyState = 3;
    }

    receive(data: unknown) {
      for (const listener of this.listeners.get("message") ?? []) listener({ data });
    }

    json(message: unknown) {
      this.receive(JSON.stringify(message));
    }

    drop(code: number, reason = "") {
      this.readyState = 3;
      for (const listener of this.listeners.get("close") ?? []) listener({ code, reason });
    }
  }
  return { FakeSocket: Socket };
});
type FakeSocketInstance = InstanceType<typeof FakeSocket>;

vi.mock("@/lib/CapabilitiesContext", () => ({
  useServerInfo: () => ({ chrome_browser_profile_setup: true }),
}));
vi.mock("@/hooks/useSessionLabel", () => ({ useSessionLabel: () => null }));
vi.mock("@/lib/openLinkInApp", () => ({ openLinkOutsideChromeBrowser: () => true }));
vi.mock("./macChromeChoice", () => ({
  chooseMacChrome: vi.fn(),
  takeOverOnThisMac: vi.fn(),
  sessionBoundToThisMac: vi.fn(async () => true),
}));
vi.mock("./chromeBrowserSetupApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SetupApiModule>()),
  resetChromeBrowser: vi.fn(),
  chromeBrowserMenuOptions: vi.fn(async () => ({ signIn: false, copySignIns: false })),
}));

class FakeServerSocket extends FakeSocket {
  constructor() {
    super();
    FakeSocket.server.push(this);
  }
}

vi.mock("./macChromeLocalSocket", async (importOriginal) => ({
  ...(await importOriginal<typeof LocalSocketModule>()),
  MacChromeLocalSocket: class extends FakeSocket {
    constructor() {
      super();
      FakeSocket.mac.push(this);
    }
  },
}));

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

let bridge: MacChromeViewerBridge;
let consent: ReturnType<typeof vi.fn<MacChromeViewerBridge["consent"]>>;
let network = settingsRouteTable([]);

function chooses(choice: MacChromeChoice) {
  vi.mocked(chooseMacChrome).mockResolvedValue(choice);
}

async function settle() {
  await act(async () => {
    await Promise.resolve();
  });
}

/** Mount the pane, have the host say it has no Chrome, and let the pane decide. */
async function hostHasNoChrome(code = 4404) {
  render(<ChromeBrowserPane conversationId="conv_1" />);
  await act(async () => FakeSocket.server[0].drop(code));
  await settle();
}

async function goLive(socket: FakeSocketInstance) {
  await act(async () => {
    socket.json({ type: "ready", read_only: false, tab_controls: true, tab_requests: true });
    socket.json(STATE);
    socket.json({ type: "profile", status: "ready" });
  });
}

beforeEach(() => {
  forgetAgentUsesThisMacChrome("conv_1");
  FakeSocket.server = [];
  FakeSocket.mac = [];
  vi.stubGlobal("WebSocket", FakeServerSocket);
  network = settingsRouteTable([
    {
      url: "/v1/chrome_browser/profile_setup",
      body: { deployment: { copy_sign_in_domains: ["example.com"] } },
    },
  ]);
  vi.stubGlobal("fetch", network.fetch);
  const reply = (body: Record<string, unknown>) => vi.fn(async () => body);
  consent = vi.fn(async (): Promise<boolean | null> => true);
  bridge = {
    version: 1,
    deviceId: async () => "mac-this",
    consent,
    agent: vi.fn(),
    attachViewer: vi.fn(),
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
  };
  // The agent part of the bridge beside the viewer part, as the preload exposes them.
  vi.stubGlobal("omnigentDesktop", { kind: "electron", macChrome: bridge });
  vi.mocked(chooseMacChrome).mockReset();
  vi.mocked(takeOverOnThisMac).mockReset();
  chooses({ kind: "none" });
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
});

describe("ChromeBrowserPane on the desktop's Mac Chrome", () => {
  it("shows this Mac's Chrome once the host says it has none", async () => {
    chooses({ kind: "mac", bind: false });
    await hostHasNoChrome();
    expect(chooseMacChrome).toHaveBeenCalledWith(
      expect.objectContaining({ sessionId: "conv_1", readOnly: false }),
    );
    expect(FakeSocket.mac).toHaveLength(1);
    await goLive(FakeSocket.mac[0]);
    expect(screen.getByRole("textbox", { name: "Address bar" })).toHaveValue(
      "https://example.com/",
    );
    expect(screen.getByText("This Mac")).toBeInTheDocument();
    await act(async () => FakeSocket.mac[0].receive(frame(1)));
    await vi.waitFor(() =>
      expect(FakeSocket.mac[0].sent).toContainEqual({ type: "frame_ack", seq: 1 }),
    );
    // The host's Chrome isn't dialed again.
    expect(FakeSocket.server).toHaveLength(1);
  });

  it("keeps a session with a host Chrome on the host", async () => {
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive(FakeSocket.server[0]);
    expect(chooseMacChrome).not.toHaveBeenCalled();
    expect(FakeSocket.mac).toHaveLength(0);
    expect(screen.queryByText("This Mac")).not.toBeInTheDocument();
  });

  it("moves to this Mac's Chrome once the agent acts there, though the host has a Chrome", async () => {
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive(FakeSocket.server[0]);
    // Another session's agent changes nothing here.
    await act(async () => notifyMacChromeAction("conv_2", "navigate"));
    expect(FakeSocket.mac).toHaveLength(0);
    await act(async () => notifyMacChromeAction("conv_1", "click"));
    expect(FakeSocket.server[0].readyState).toBe(3);
    expect(FakeSocket.mac).toHaveLength(1);
    await goLive(FakeSocket.mac[0]);
    expect(screen.getByText("This Mac")).toBeInTheDocument();
  });

  it("shows the agent's Mac Chrome at once on the next attach", async () => {
    await act(async () => notifyMacChromeAction("conv_1", "navigate"));
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await settle();
    expect(FakeSocket.server).toHaveLength(0);
    expect(FakeSocket.mac).toHaveLength(1);
    expect(chooseMacChrome).not.toHaveBeenCalled();
  });

  it("goes back to the host once another Mac took the session", async () => {
    await act(async () => notifyMacChromeAction("conv_1", "navigate"));
    vi.mocked(sessionBoundToThisMac).mockResolvedValueOnce(false);
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await settle();
    expect(FakeSocket.mac).toHaveLength(0);
    expect(FakeSocket.server).toHaveLength(1);
  });

  it("goes back to the host's Chrome when the agent's action ran embedded after all", async () => {
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive(FakeSocket.server[0]);
    await act(async () => notifyMacChromeAction("conv_1", "navigate"));
    expect(FakeSocket.mac).toHaveLength(1);
    await act(async () => noteEmbeddedFallback("conv_1", "navigate"));
    expect(FakeSocket.mac[0].readyState).toBe(3);
    expect(FakeSocket.server).toHaveLength(2);
  });

  it("goes back to host first once the agent's use of this Mac is stopped", async () => {
    await act(async () => notifyMacChromeAction("conv_1", "navigate"));
    const { unmount } = render(<ChromeBrowserPane conversationId="conv_1" />);
    await settle();
    await goLive(FakeSocket.mac[0]);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Browser menu" }));
    await user.click(
      await screen.findByRole("menuitem", { name: "Stop this session's agent using this Chrome" }),
    );
    unmount();
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await settle();
    expect(FakeSocket.server).toHaveLength(1);
  });

  it("says when the session runs on another Mac, and moves it here on request", async () => {
    chooses({ kind: "elsewhere", canTakeOver: true });
    vi.mocked(takeOverOnThisMac).mockResolvedValue(true);
    await hostHasNoChrome();
    expect(screen.getByRole("status")).toHaveTextContent(
      "This session's Chrome runs in the Omnigent desktop app on your Mac.",
    );
    chooses({ kind: "mac", bind: false });
    await userEvent.click(screen.getByRole("button", { name: "Use this Mac's Chrome instead" }));
    await settle();
    expect(takeOverOnThisMac).toHaveBeenCalledWith("conv_1");
    // The host is asked first again; it still has no Chrome, so this Mac's shows.
    expect(FakeSocket.server).toHaveLength(2);
    await act(async () => FakeSocket.server[1].drop(4404));
    await settle();
    expect(FakeSocket.mac).toHaveLength(1);
  });

  it("asks the host and the server again when the binding can't be read", async () => {
    vi.useFakeTimers();
    chooses({ kind: "retry" });
    await hostHasNoChrome();
    expect(FakeSocket.mac).toHaveLength(0);
    expect(screen.getByRole("status")).toHaveTextContent("Reconnecting to the Chrome browser…");
    chooses({ kind: "mac", bind: false });
    await act(async () => {
      vi.advanceTimersByTime(30_000);
    });
    expect(FakeSocket.server).toHaveLength(2);
    await act(async () => FakeSocket.server[1].drop(4404));
    await settle();
    expect(chooseMacChrome).toHaveBeenCalledTimes(2);
    expect(FakeSocket.mac).toHaveLength(1);
  });

  it("points a plain browser to the Mac without offering to move it", async () => {
    vi.stubGlobal("omnigentDesktop", undefined);
    chooses({ kind: "elsewhere", canTakeOver: false });
    await hostHasNoChrome();
    expect(chooseMacChrome).toHaveBeenCalledWith(expect.objectContaining({ bridge: null }));
    expect(screen.getByRole("status")).toHaveTextContent("Open the desktop app there to see it.");
    expect(
      screen.queryByRole("button", { name: "Use this Mac's Chrome instead" }),
    ).not.toBeInTheDocument();
  });

  it("resets the Mac's Chrome from the ⋯ menu, not the host's", async () => {
    chooses({ kind: "mac", bind: false });
    await hostHasNoChrome();
    await goLive(FakeSocket.mac[0]);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Browser menu" }));
    await user.click(screen.getByRole("menuitem", { name: "Reset browser…" }));
    expect(
      screen.getByText(/Every session using your Mac's Chrome loses its sign-ins/),
    ).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Reset browser" }));
    expect(vi.mocked(bridge.resetBrowser)).toHaveBeenCalledOnce();
    expect(resetChromeBrowser).not.toHaveBeenCalled();
  });

  it("stops this session's agent using the Mac's Chrome, so it asks again", async () => {
    chooses({ kind: "mac", bind: false });
    await hostHasNoChrome();
    await goLive(FakeSocket.mac[0]);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Browser menu" }));
    await user.click(
      await screen.findByRole("menuitem", { name: "Stop this session's agent using this Chrome" }),
    );
    expect(consent).toHaveBeenCalledWith("conv_1", "revoke", undefined);
    expect(
      await screen.findByText("This session's agent asks again before it uses your Mac's Chrome."),
    ).toBeVisible();
  });

  it("asks again for a session whose agent was turned down", async () => {
    // Turned down before: "get" says no; asking again gets a yes.
    consent.mockImplementation(async (_session: string, op: string) => op !== "get");
    chooses({ kind: "mac", bind: false });
    await hostHasNoChrome();
    await goLive(FakeSocket.mac[0]);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Browser menu" }));
    expect(
      screen.queryByRole("menuitem", { name: "Stop this session's agent using this Chrome" }),
    ).not.toBeInTheDocument();
    await user.click(
      await screen.findByRole("menuitem", { name: "Let this session's agent use this Chrome…" }),
    );
    expect(consent).toHaveBeenCalledWith("conv_1", "ask", { again: true });
  });

  it("says so when asking again is turned down, as within a moment of a Don't Allow", async () => {
    consent.mockImplementation(async () => false);
    chooses({ kind: "mac", bind: false });
    await hostHasNoChrome();
    await goLive(FakeSocket.mac[0]);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Browser menu" }));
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
    chooses({ kind: "mac", bind: false });
    await hostHasNoChrome();
    await goLive(FakeSocket.mac[0]);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Browser menu" }));
    await user.click(screen.getByRole("menuitem", { name: "Add sign-ins…" }));
    await vi.waitFor(() =>
      expect(vi.mocked(bridge.previewCopySignIns)).toHaveBeenCalledWith(
        ["example.com"],
        expect.objectContaining({ userId: expect.any(String) }),
      ),
    );
    expect(await screen.findByText(/Filled in from this server's sign-in setting/)).toBeVisible();
  });

  it("waits while the sign-in window is open, then attaches again", async () => {
    chooses({ kind: "mac", bind: false });
    await hostHasNoChrome();
    vi.useFakeTimers();
    await act(async () => FakeSocket.mac[0].drop(4409, "Signing in"));
    expect(FakeSocket.mac).toHaveLength(1);
    await act(async () => {
      vi.advanceTimersByTime(2_000);
    });
    expect(FakeSocket.mac).toHaveLength(2);
    expect(FakeSocket.server).toHaveLength(1);
  });

  it("offers Retry when the Mac's Chrome sends no picture", async () => {
    chooses({ kind: "mac", bind: false });
    await hostHasNoChrome();
    vi.useFakeTimers();
    await goLive(FakeSocket.mac[0]);
    await act(async () => {
      vi.advanceTimersByTime(2_000);
    });
    expect(screen.getByText("Waiting for your Mac's Chrome to show the page…")).toBeVisible();
  });

  it("leaves an offline runner's session on the host's message, without asking", async () => {
    chooses({ kind: "mac", bind: false });
    await hostHasNoChrome(4503);
    expect(chooseMacChrome).not.toHaveBeenCalled();
    expect(FakeSocket.mac).toHaveLength(0);
    expect(screen.getByRole("status")).toHaveTextContent("This session isn't running right now.");
  });

  it("says Chrome isn't installed, and stops dialing, on a Mac without it", async () => {
    vi.useFakeTimers();
    chooses({ kind: "unavailable", reason: "chrome_not_installed" });
    await hostHasNoChrome();
    expect(screen.getByRole("status")).toHaveTextContent(
      "Google Chrome isn't installed on this Mac.",
    );
    await act(async () => {
      vi.advanceTimersByTime(120_000);
    });
    expect(FakeSocket.mac).toHaveLength(0);
    expect(FakeSocket.server).toHaveLength(1);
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
    chooses({ kind: "mac", bind: false });
    await hostHasNoChrome();
    await goLive(FakeSocket.mac[0]);
    expect(await screen.findByRole("button", { name: "Set up browser" })).toBeVisible();
    // The next page doesn't match, so the card goes.
    await act(async () =>
      FakeSocket.mac[0].json({ ...STATE, url: "https://other.example.org/", tab_id: "t1" }),
    );
    expect(screen.queryByRole("button", { name: "Set up browser" })).not.toBeInTheDocument();
  });
});
