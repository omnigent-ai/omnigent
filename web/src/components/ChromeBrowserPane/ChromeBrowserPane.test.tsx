import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type * as HostModule from "@/lib/host";
import { isDatabricksWorkspace, isHostRoutingEnabled } from "@/lib/host";
import { clearHostKeyless, setSessionHost } from "@/lib/sessionHost";
import { queueChromeBrowserLink } from "@/lib/chromeBrowserLinks";
import { settingsRouteTable } from "@/test/settingsPageRoutes";
import { ChromeBrowserPane, type ChromeBrowserPaneProps } from "./ChromeBrowserPane";
import {
  queueChromeBrowserNewTab,
  queueChromeBrowserClose,
  takeChromeBrowserNewTabs,
} from "@/lib/chromeBrowserCommands";
import { readSessionWorkspaceState, writeSessionWorkspaceState } from "@/lib/sessionWorkspaceState";
import { resetChromeBrowserTabsForTests, useChromeBrowserTab } from "./useChromeBrowserTab";
import { chromeBrowserDesignTabId, isChromeBrowserDrawing } from "./chromeBrowserDrawing";
import {
  closeTool,
  resetDesignTools,
} from "@/components/BrowserPane/designTools/core/designToolsStore";
import type * as SetupApiModule from "./chromeBrowserSetupApi";
import { PAGE_AWAY_GRACE_MS } from "./ChromeBrowserDrawTools";
import {
  cancelChromeBrowserSetup,
  chromeBrowserMenuOptions,
  copySignIns,
  getChromeBrowserSetup,
  previewCopySignIns,
  resetChromeBrowser,
  startChromeBrowserSetup,
} from "./chromeBrowserSetupApi";

vi.mock("./chromeBrowserSetupApi", async (importOriginal) => ({
  // The hint's host_chrome client words its errors with these.
  errorText: (await importOriginal<typeof SetupApiModule>()).errorText,
  UNREACHABLE: (await importOriginal<typeof SetupApiModule>()).UNREACHABLE,
  startChromeBrowserSetup: vi.fn(),
  getChromeBrowserSetup: vi.fn(),
  cancelChromeBrowserSetup: vi.fn(),
  resetChromeBrowser: vi.fn(),
  chromeBrowserMenuOptions: vi.fn(),
  previewCopySignIns: vi.fn(),
  copySignIns: vi.fn(),
}));

// The server, as the tab's hint asks it; each test sets what the host_chrome route answers.
let network = settingsRouteTable([]);
const HINT_HOST_CHROME_URL = "/v1/hosts/host_hint/chrome_browser/host_chrome";

const NO_MENU_OPTIONS = { signIn: false, copySignIns: false };
const SIGN_IN_ONLY = { signIn: true, copySignIns: false };

// Whether the server serves the setup routes; an older server doesn't.
let serverHasSetup = true;

vi.mock("@/lib/CapabilitiesContext", () => ({
  useServerInfo: () => ({ chrome_browser_profile_setup: serverHasSetup }),
}));

// Where a page this tab can't open goes instead: true when the in-app or system browser took it.
const openElsewhere = vi.fn((_conversationId: string, _url: string) => true);
vi.mock("@/lib/openLinkInApp", () => ({
  openLinkOutsideChromeBrowser: (conversationId: string, url: string) =>
    openElsewhere(conversationId, url),
}));

vi.mock("@/hooks/useSessionLabel", () => ({
  useSessionLabel: (sessionId: string | null) =>
    sessionId === "conv_2" ? { title: "Check on-call schedule", isSubagent: false } : null,
}));

vi.mock("@/lib/host", async (importOriginal) => ({
  ...(await importOriginal<typeof HostModule>()),
  isDatabricksWorkspace: vi.fn(() => false),
  isHostRoutingEnabled: vi.fn(() => false),
}));

class FakeWebSocket {
  static readonly OPEN = 1;
  static instances: FakeWebSocket[] = [];
  readyState = FakeWebSocket.OPEN;
  binaryType = "blob";
  sent: Record<string, unknown>[] = [];
  readonly url: string;
  private listeners = new Map<string, ((event: unknown) => void)[]>();

  constructor(url: string) {
    this.url = url;
    FakeWebSocket.instances.push(this);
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

  receive(data: unknown) {
    for (const listener of this.listeners.get("message") ?? []) listener({ data });
  }

  receiveJson(message: unknown) {
    this.receive(JSON.stringify(message));
  }

  closed(code: number) {
    for (const listener of this.listeners.get("close") ?? []) listener({ code });
  }

  drop(code: number) {
    this.readyState = 3;
    for (const listener of this.listeners.get("close") ?? []) listener({ code });
  }

  sentOfType(type: string) {
    return this.sent.filter((message) => message.type === type);
  }
}

function frame(seq: number, width: number, height: number): ArrayBuffer {
  const header = new TextEncoder().encode(JSON.stringify({ seq, width, height }));
  const bytes = new Uint8Array(4 + header.length + 2);
  new DataView(bytes.buffer).setUint32(0, header.length);
  bytes.set(header, 4);
  return bytes.buffer;
}

const STATE = {
  type: "state",
  url: "https://example.com/",
  title: "Home",
  can_go_back: true,
  can_go_forward: false,
  loading: false,
  tab_id: "t1",
  tabs: [{ id: "t1", title: "Home", url: "https://example.com/" }],
};

function socket(index = 0): FakeWebSocket {
  return FakeWebSocket.instances[index];
}

async function goLiveOn(index: number, readOnly = false) {
  await act(async () => {
    socket(index).receiveJson({ type: "ready", read_only: readOnly });
    socket(index).receiveJson(STATE);
  });
}

async function goLive(readOnly = false) {
  await goLiveOn(0, readOnly);
}

const drawImage = vi.fn();

function drawnImages(): unknown[] {
  return drawImage.mock.calls.map((call) => call[0]);
}

function typeAddress(value: string) {
  const address = screen.getByRole("textbox", { name: "Address bar" });
  fireEvent.change(address, { target: { value } });
  fireEvent.keyDown(address, { key: "Enter" });
}

async function showProfile(profile: Record<string, unknown>, index = 0) {
  await act(async () => {
    socket(index).receiveJson({ type: "profile", ...profile });
  });
}

beforeEach(() => {
  vi.mocked(isDatabricksWorkspace).mockReturnValue(false);
  vi.mocked(isHostRoutingEnabled).mockReturnValue(false);
  for (const call of [
    startChromeBrowserSetup,
    getChromeBrowserSetup,
    cancelChromeBrowserSetup,
    resetChromeBrowser,
    chromeBrowserMenuOptions,
    previewCopySignIns,
    copySignIns,
  ]) {
    vi.mocked(call).mockReset();
  }
  serverHasSetup = true;
  network = settingsRouteTable([]);
  vi.stubGlobal("fetch", network.fetch);
  vi.mocked(startChromeBrowserSetup).mockResolvedValue({ status: "started" });
  vi.mocked(getChromeBrowserSetup).mockResolvedValue({ status: "idle" });
  vi.mocked(cancelChromeBrowserSetup).mockResolvedValue({ status: "ok" });
  vi.mocked(resetChromeBrowser).mockResolvedValue({ status: "ok" });
  vi.mocked(chromeBrowserMenuOptions).mockResolvedValue(NO_MENU_OPTIONS);
  FakeWebSocket.instances = [];
  vi.stubGlobal("WebSocket", FakeWebSocket);
  vi.stubGlobal(
    "createImageBitmap",
    vi.fn(async () => ({ width: 1280, height: 800, close: vi.fn() })),
  );
  drawImage.mockClear();
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue({
    drawImage,
  } as unknown as CanvasRenderingContext2D);
  vi.spyOn(HTMLCanvasElement.prototype, "getBoundingClientRect").mockReturnValue({
    left: 10,
    top: 20,
    width: 640,
    height: 400,
  } as DOMRect);
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

/** Paint a frame and give Draw the 2D context and stage box it needs; Draw's button. */
async function drawOnFrame(): Promise<HTMLElement> {
  await act(async () => socket().receive(frame(1, 1280, 800)));
  vi.mocked(HTMLCanvasElement.prototype.getContext).mockReturnValue(
    new Proxy({}, { get: () => vi.fn() }) as unknown as CanvasRenderingContext2D,
  );
  vi.spyOn(HTMLDivElement.prototype, "getBoundingClientRect").mockReturnValue({
    left: 10,
    top: 20,
    width: 640,
    height: 400,
  } as DOMRect);
  return screen.findByRole("button", { name: "Draw on the page" });
}

/** Open Draw on a freshly painted frame of the live page. */
async function openDrawOnFrame(): Promise<void> {
  fireEvent.click(await drawOnFrame());
}

describe("ChromeBrowserPane", () => {
  it("attaches to the session's stream and shows the page's address once live", async () => {
    render(<ChromeBrowserPane conversationId="conv_1" />);

    expect(socket().url).toContain("/v1/sessions/conv_1/resources/chrome_browser/attach");
    expect(screen.getByRole("status")).toHaveTextContent("Connecting to the Chrome browser…");

    await goLive();

    expect(screen.queryByRole("status")).toBeNull();
    expect(screen.getByRole("textbox", { name: "Address bar" })).toHaveValue(
      "https://example.com/",
    );
    expect(screen.getByRole("button", { name: "Go back" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Go forward" })).toBeDisabled();
  });

  it("acknowledges each frame after drawing it", async () => {
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive();

    await act(async () => {
      socket().receive(frame(7, 1280, 800));
    });

    await waitFor(() =>
      expect(socket().sentOfType("frame_ack")).toEqual([{ type: "frame_ack", seq: 7 }]),
    );
  });

  it("asks for the page at the screen's pixel density, again when the density changes", async () => {
    let resizeStage: (width: number, height: number) => void = () => {};
    vi.stubGlobal(
      "ResizeObserver",
      class {
        constructor(callback: ResizeObserverCallback) {
          resizeStage = (width, height) =>
            callback(
              [{ contentRect: { width, height } } as ResizeObserverEntry],
              this as unknown as ResizeObserver,
            );
        }
        observe() {}
        disconnect() {}
      },
    );
    const densityListeners = new Map<string, () => void>();
    vi.stubGlobal("matchMedia", (query: string) => ({
      addEventListener: (_type: string, listener: () => void) =>
        densityListeners.set(query, listener),
      removeEventListener: (_type: string, listener: () => void) => {
        // Only the listener that was added comes off, as with a real MediaQueryList.
        if (densityListeners.get(query) === listener) densityListeners.delete(query);
      },
    }));
    vi.stubGlobal("devicePixelRatio", 2);
    const { unmount } = render(<ChromeBrowserPane conversationId="conv_1" />);
    act(() => resizeStage(800.4, 600));
    await goLive();

    vi.stubGlobal("devicePixelRatio", 1);
    act(() => densityListeners.get("(resolution: 2dppx)")?.());

    expect(socket().sentOfType("resize")).toEqual([
      { type: "resize", width: 800, height: 600, device_scale_factor: 2 },
      { type: "resize", width: 800, height: 600, device_scale_factor: 1 },
    ]);
    expect([...densityListeners.keys()]).toEqual(["(resolution: 1dppx)"]);
    unmount();
    expect(densityListeners.size).toBe(0);
  });

  it("draws and acknowledges a frame only on the socket it came from", async () => {
    vi.useFakeTimers();
    let finishOldDecode: (bitmap: ImageBitmap) => void = () => {};
    const oldBitmap = { width: 1280, height: 800, close: vi.fn() } as unknown as ImageBitmap;
    vi.mocked(createImageBitmap).mockImplementationOnce(
      () =>
        new Promise<ImageBitmap>((resolve) => {
          finishOldDecode = resolve;
        }),
    );
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive();
    await act(async () => socket(0).receive(frame(500, 1280, 800)));

    act(() => socket(0).drop(4502));
    act(() => {
      vi.advanceTimersByTime(120_000);
    });
    await goLiveOn(1);
    await act(async () => socket(1).receive(frame(1, 1280, 800)));
    await act(async () => finishOldDecode(oldBitmap));
    await act(async () => socket(1).receive(frame(2, 1280, 800)));

    expect(drawnImages()).not.toContain(oldBitmap);
    expect(drawnImages()).toHaveLength(2);
    expect(socket(0).sentOfType("frame_ack")).toEqual([]);
    expect(socket(1).sentOfType("frame_ack")).toEqual([
      { type: "frame_ack", seq: 1 },
      { type: "frame_ack", seq: 2 },
    ]);
  });

  it("drops a frame it can't decode and still acknowledges it", async () => {
    vi.mocked(createImageBitmap).mockRejectedValueOnce(new Error("bad jpeg"));
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive();

    await act(async () => socket().receive(frame(3, 1280, 800)));

    await waitFor(() =>
      expect(socket().sentOfType("frame_ack")).toEqual([{ type: "frame_ack", seq: 3 }]),
    );
    expect(drawnImages()).toEqual([]);
  });

  it("skips a frame whose picture doesn't match its header, still acknowledging it", async () => {
    const bitmap = (width: number, height: number) =>
      ({ width, height, close: vi.fn() }) as unknown as ImageBitmap;
    // Chrome can send a backgrounded tab's old picture under the new page size.
    const stale = bitmap(576, 321);
    const current = bitmap(1152, 1720);
    vi.mocked(createImageBitmap).mockResolvedValueOnce(stale).mockResolvedValueOnce(current);
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive();

    await act(async () => socket().receive(frame(4, 576, 860)));
    await act(async () => socket().receive(frame(5, 576, 860)));

    // The next frame, at twice the page's pixels, has the same shape and is drawn.
    expect(drawnImages()).toEqual([current]);
    expect(socket().sentOfType("frame_ack")).toEqual([
      { type: "frame_ack", seq: 4 },
      { type: "frame_ack", seq: 5 },
    ]);
  });

  it("sends a move, press and release that arrive within one frame, in order", async () => {
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive();
    await act(async () => socket().receive(frame(1, 1280, 800)));
    const page = screen.getByRole("application");

    fireEvent.mouseMove(page, { clientX: 330, clientY: 220, buttons: 0 });
    fireEvent.mouseDown(page, { clientX: 330, clientY: 220, button: 0, buttons: 1 });
    fireEvent.mouseUp(page, { clientX: 330, clientY: 220, button: 0, buttons: 0 });

    expect(
      socket()
        .sentOfType("mouse")
        .map((message) => message.event),
    ).toEqual(["move", "down", "up"]);
  });

  it("releases a drag let go outside the canvas, and keys held when focus leaves", async () => {
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive();
    const page = screen.getByRole("application");

    fireEvent.mouseDown(page, { clientX: 330, clientY: 220, button: 0, buttons: 1 });
    fireEvent.mouseUp(document.body, { clientX: 700, clientY: 220, button: 0, buttons: 0 });
    fireEvent.mouseUp(document.body, { button: 0, buttons: 0 });
    fireEvent.keyDown(page, { key: "Shift", code: "ShiftLeft", keyCode: 16, shiftKey: true });
    fireEvent.blur(page);

    expect(
      socket()
        .sentOfType("mouse")
        .map((message) => message.event),
    ).toEqual(["down", "up"]);
    expect(socket().sentOfType("key")).toEqual([
      expect.objectContaining({ event: "down", key: "Shift" }),
      expect.objectContaining({ event: "up", key: "Shift" }),
    ]);
  });

  it("sends presses in the page's own pixels, and typed keys", async () => {
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive();
    await act(async () => {
      socket().receive(frame(1, 1280, 800));
    });
    await waitFor(() => expect(socket().sentOfType("frame_ack")).toHaveLength(1));
    const page = screen.getByRole("application");

    // The canvas is drawn at half the page's size, 10px right and 20px down.
    fireEvent.mouseDown(page, { clientX: 330, clientY: 220, button: 0, buttons: 1 });
    fireEvent.keyDown(page, { key: "a", code: "KeyA", keyCode: 65 });

    expect(socket().sentOfType("mouse")).toEqual([
      expect.objectContaining({ event: "down", x: 640, y: 400, button: "left", buttons: 1 }),
    ]);
    expect(socket().sentOfType("key")).toEqual([
      expect.objectContaining({ event: "down", key: "a", text: "a", key_code: 65 }),
    ]);
  });

  it("navigates to a typed address, adding the scheme", async () => {
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive();
    const address = screen.getByRole("textbox", { name: "Address bar" });

    fireEvent.change(address, { target: { value: "example.org/docs" } });
    fireEvent.keyDown(address, { key: "Enter" });
    fireEvent.click(screen.getByRole("button", { name: "Reload" }));

    expect(socket().sentOfType("navigate")).toEqual([
      { type: "navigate", url: "https://example.org/docs" },
    ]);
    expect(socket().sentOfType("reload")).toHaveLength(1);
  });

  /** Live on a painted frame, with the 2D context and stage box Draw needs; its button. */
  async function liveForDraw(readOnly = false) {
    render(<ChromeBrowserPane conversationId="conv_1" readOnly={readOnly} />);
    await goLive(readOnly);
    return drawOnFrame();
  }

  const pressPage = (page: HTMLElement) =>
    fireEvent.mouseDown(page, { clientX: 330, clientY: 220, button: 0, buttons: 1 });

  it("sends no input to the page while Draw holds a still of it", async () => {
    const draw = await liveForDraw();
    await act(async () => {
      socket().receiveJson({
        ...STATE,
        can_go_forward: true,
        tabs: [...STATE.tabs, { id: "t2", title: "Docs", url: "https://docs.example.com/" }],
      });
    });

    // A move queued for the next frame, then Draw opens (from the keyboard, say) before it runs.
    let nextFrame: FrameRequestCallback | null = null;
    vi.spyOn(window, "requestAnimationFrame").mockImplementation((callback) => {
      nextFrame = callback;
      return 1;
    });
    vi.spyOn(window, "cancelAnimationFrame").mockImplementation(() => {});
    fireEvent.mouseMove(screen.getByRole("application"), { clientX: 330, clientY: 220 });
    expect(nextFrame).not.toBeNull();

    await act(async () => fireEvent.click(draw));
    expect(screen.getByTestId("draw-layer")).toBeInTheDocument();
    act(() => nextFrame?.(0));
    const page = screen.getByRole("img", { name: "Chrome browser: Home" });
    pressPage(page);
    fireEvent.keyDown(page, { key: "a", code: "KeyA", keyCode: 65 });
    fireEvent.wheel(page, { deltaY: 120 });
    fireEvent.paste(page, { clipboardData: { getData: () => "pasted" } });
    for (const name of ["Go back", "Go forward", "Reload"]) {
      expect(screen.getByRole("button", { name })).toBeDisabled();
    }
    const address = screen.getByRole("textbox", { name: "Address bar" });
    expect(address).toHaveAttribute("readonly");
    fireEvent.keyDown(address, { key: "Enter" });
    expect(socket().sentOfType("navigate")).toEqual([]);
    expect(screen.getByRole("combobox", { name: "Browser tab" })).toBeDisabled();
    expect(socket().sentOfType("mouse")).toEqual([]);
    expect(socket().sentOfType("key")).toEqual([]);
    expect(socket().sentOfType("text")).toEqual([]);
    // Frames still arrive, are painted underneath the still, and are acknowledged.
    drawImage.mockClear();
    vi.mocked(HTMLCanvasElement.prototype.getContext).mockReturnValue({
      drawImage,
    } as unknown as CanvasRenderingContext2D);
    await act(async () => socket().receive(frame(2, 1280, 800)));
    await waitFor(() => expect(drawnImages()).toHaveLength(1));
    await waitFor(() =>
      expect(socket().sentOfType("frame_ack")).toContainEqual({ type: "frame_ack", seq: 2 }),
    );

    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Close Draw" })));
    pressPage(screen.getByRole("application"));
    expect(socket().sentOfType("mouse")).toHaveLength(1);
  });

  it("closes Draw, saying so, when the page shown changes under the still", async () => {
    const draw = await liveForDraw();
    await act(async () => fireEvent.click(draw));
    expect(screen.getByTestId("draw-layer")).toBeInTheDocument();

    // An agent navigates the tab.
    await act(async () => {
      socket().receiveJson({ ...STATE, url: "https://example.org/elsewhere" });
    });

    expect(screen.queryByTestId("draw-layer")).toBeNull();
    expect(screen.getByText("The page changed, so the tool closed.")).toBeInTheDocument();
  });

  it("lets go of a button and key held when Draw opens, and sends nothing when they're released", async () => {
    const draw = await liveForDraw();
    const page = screen.getByRole("application");
    fireEvent.mouseDown(page, { clientX: 330, clientY: 220, button: 2, buttons: 2 });
    fireEvent.keyDown(page, { key: "Shift", code: "ShiftLeft", keyCode: 16, shiftKey: true });

    // Draw opens with the right button and Shift still down.
    await act(async () => fireEvent.click(draw));
    expect(socket().sentOfType("mouse")).toEqual([
      expect.objectContaining({ event: "down", button: "right", buttons: 2 }),
      expect.objectContaining({ event: "up", button: "right", buttons: 0 }),
    ]);
    expect(socket().sentOfType("key")).toEqual([
      expect.objectContaining({ event: "down", key: "Shift" }),
      expect.objectContaining({ event: "up", key: "Shift" }),
    ]);

    fireEvent.mouseUp(document.body, { clientX: 400, clientY: 300, button: 2, buttons: 0 });
    fireEvent.keyUp(page, { key: "Shift", code: "ShiftLeft", keyCode: 16 });
    fireEvent.blur(page);
    expect(socket().sentOfType("mouse")).toHaveLength(2);
    expect(socket().sentOfType("key")).toHaveLength(2);
  });

  it.each([
    ["the in-app or system browser takes it", true],
    ["nothing else can take it, so the tab offers it", false],
  ])(
    "opens a chat link elsewhere at once while Draw is open: %s",
    async (_how, openedElsewhere) => {
      openElsewhere.mockClear();
      openElsewhere.mockReturnValue(openedElsewhere);
      try {
        const draw = await liveForDraw();
        await act(async () => fireEvent.click(draw));
        vi.useFakeTimers();
        act(() => queueChromeBrowserLink("conv_1", "https://docs.example.com/"));

        expect(openElsewhere.mock.calls).toEqual([["conv_1", "https://docs.example.com/"]]);
        if (openedElsewhere) {
          expect(screen.getByRole("status")).toHaveTextContent("opened in another browser");
        } else {
          expect(screen.getByRole("link", { name: "Open it in a new tab" })).toHaveAttribute(
            "href",
            "https://docs.example.com/",
          );
        }
        // Nothing waits to replay it: not after the link's wait, nor when Draw closes.
        act(() => {
          vi.advanceTimersByTime(20_000);
        });
        await act(async () => fireEvent.click(screen.getByRole("button", { name: "Close Draw" })));
        expect(socket().sentOfType("navigate")).toEqual([]);
        expect(openElsewhere).toHaveBeenCalledTimes(1);
      } finally {
        openElsewhere.mockReturnValue(true);
      }
    },
  );

  it("takes input again when Draw fails while open", async () => {
    // The failure is expected: keep React's and jsdom's reports of it out of the output.
    vi.spyOn(console, "error").mockImplementation(() => {});
    const quiet = (event: ErrorEvent) => event.preventDefault();
    window.addEventListener("error", quiet);
    const draw = await liveForDraw();
    // The still is copied, then its canvas loses its context as Draw renders it.
    const context = HTMLCanvasElement.prototype.getContext("2d");
    let contexts = 0;
    vi.mocked(HTMLCanvasElement.prototype.getContext).mockImplementation(() => {
      contexts += 1;
      if (contexts > 1) throw new Error("The canvas lost its context.");
      return context;
    });
    try {
      await act(async () => fireEvent.click(draw));
    } finally {
      window.removeEventListener("error", quiet);
    }

    expect(contexts).toBeGreaterThan(1);
    expect(screen.queryByRole("button", { name: "Draw on the page" })).toBeNull();
    pressPage(screen.getByRole("application"));
    expect(socket().sentOfType("mouse")).toHaveLength(1);
  });

  it.each([
    [
      "a sign-in card covers the page",
      async () => {
        await showProfile({ status: "needs_setup" });
        expect(screen.getByRole("button", { name: "Set up browser" })).toBeInTheDocument();
      },
    ],
    ["the stream drops and doesn't come back soon", async () => act(() => socket().drop(1006))],
  ])("closes Draw when %s", async (_how, pageGoes) => {
    const draw = await liveForDraw();
    await act(async () => fireEvent.click(draw));
    vi.useFakeTimers();
    await pageGoes();
    expect(screen.getByTestId("draw-layer")).toBeInTheDocument();
    act(() => {
      vi.advanceTimersByTime(PAGE_AWAY_GRACE_MS);
    });
    expect(screen.queryByTestId("draw-layer")).toBeNull();
  });

  it("keeps a 2x frame's own pixels in Draw's still", async () => {
    // A HiDPI frame: the page's 1280x800 CSS pixels, painted at twice the density.
    vi.mocked(createImageBitmap).mockResolvedValue({
      width: 2560,
      height: 1600,
      close: vi.fn(),
    } as unknown as ImageBitmap);
    const draw = await liveForDraw();
    await act(async () => fireEvent.click(draw));

    const still = screen.getByTestId("frame-still") as HTMLCanvasElement;
    expect([still.width, still.height]).toEqual([2560, 1600]);
  });

  it("lets a view-only viewer watch without sending input", async () => {
    render(<ChromeBrowserPane conversationId="conv_1" readOnly />);
    expect(socket().url).toContain("read_only=true");
    await goLive(true);

    expect(screen.getByText("View only")).toBeInTheDocument();
    fireEvent.mouseDown(screen.getByRole("img"), { clientX: 330, clientY: 220 });
    fireEvent.keyDown(screen.getByRole("textbox", { name: "Address bar" }), { key: "Enter" });
    expect(screen.getByRole("button", { name: "Reload" })).toBeDisabled();
    expect(socket().sentOfType("mouse")).toEqual([]);
    expect(socket().sentOfType("navigate")).toEqual([]);
  });

  it("says so and stops dialing when the host has no browser set up", async () => {
    vi.useFakeTimers();
    render(<ChromeBrowserPane conversationId="conv_1" />);

    act(() => socket().drop(4404));
    act(() => {
      vi.advanceTimersByTime(120_000);
    });

    expect(screen.getByRole("status")).toHaveTextContent(
      "No Chrome browser is set up on this session's host.",
    );
    expect(FakeWebSocket.instances).toHaveLength(1);
  });

  it("points the host's owner to the Settings switch when the host can run a Chrome", async () => {
    setSessionHost("conv_hint", "host_hint");
    const answer = {
      status: "ok",
      enabled: false,
      saved: false,
      requested_by_flag: false,
      external: false,
    };
    network.set({ url: HINT_HOST_CHROME_URL, body: answer });
    const { unmount } = render(
      <MemoryRouter>
        <ChromeBrowserPane conversationId="conv_hint" />
      </MemoryRouter>,
    );

    act(() => socket().drop(4404));

    expect(await screen.findByText(/Run a Chrome browser on this host/)).toBeInTheDocument();
    expect(network.answered()).toContain(`GET ${HINT_HOST_CHROME_URL}`);
    // Settings opens with this session's host picked under Machine.
    expect(screen.getByRole("link", { name: "Open Settings" })).toHaveAttribute(
      "href",
      "/settings/general?host=host_hint#chrome-browser-host-chrome",
    );
    unmount();

    // Turned on after the session's runner started: it shows at the next start.
    network.set({ url: HINT_HOST_CHROME_URL, body: { ...answer, enabled: true, saved: true } });
    render(
      <MemoryRouter>
        <ChromeBrowserPane conversationId="conv_hint" />
      </MemoryRouter>,
    );
    act(() => socket(1).drop(4404));
    expect(await screen.findByText(/Chrome browser is on now/)).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Open Settings" })).not.toBeInTheDocument();
    // Retry dials the runner again, which sees the host's Chrome once it runs.
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(FakeWebSocket.instances).toHaveLength(3);
  });

  it.each([
    [
      "someone else's host",
      { url: HINT_HOST_CHROME_URL, status: 403, body: { detail: "Forbidden" } },
    ],
    [
      "a host too old for the switch",
      {
        url: HINT_HOST_CHROME_URL,
        status: 409,
        body: { status: "not_supported", error: "Update it." },
      },
    ],
    [
      "a server without the route",
      { url: HINT_HOST_CHROME_URL, status: 404, body: { detail: "Not Found" } },
    ],
    [
      "a host using the user's own Chrome",
      {
        url: HINT_HOST_CHROME_URL,
        body: { status: "ok", enabled: false, saved: false, external: true },
      },
    ],
  ])("offers no Settings hint for %s", async (_case, route) => {
    setSessionHost("conv_hint", "host_hint");
    network.set(route);
    render(
      <MemoryRouter>
        <ChromeBrowserPane conversationId="conv_hint" />
      </MemoryRouter>,
    );

    act(() => socket().drop(4404));

    await waitFor(() => expect(network.answered()).toContain(`GET ${HINT_HOST_CHROME_URL}`));
    // The answer has reached the hint once the client's read of it settles.
    await act(async () => {});
    expect(screen.getByRole("status")).toHaveTextContent(
      "No Chrome browser is set up on this session's host.",
    );
    expect(screen.queryByRole("link", { name: "Open Settings" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Retry" })).not.toBeInTheDocument();
    expect(screen.queryByText(/Run a Chrome browser on this host/)).not.toBeInTheDocument();
  });

  it("tells a viewer who isn't the owner that the browser is owner-only", async () => {
    vi.useFakeTimers();
    render(<ChromeBrowserPane conversationId="conv_1" readOnly />);

    act(() => socket().drop(4403));
    act(() => {
      vi.advanceTimersByTime(120_000);
    });

    expect(screen.getByRole("status")).toHaveTextContent(
      "Only the session owner can see this browser.",
    );
    expect(FakeWebSocket.instances).toHaveLength(1);
  });

  it("says when the session isn't running and redials slowly", async () => {
    vi.useFakeTimers();
    render(<ChromeBrowserPane conversationId="conv_1" />);

    act(() => socket().drop(4503));
    expect(screen.getByRole("status")).toHaveTextContent("This session isn't running right now.");
    act(() => {
      vi.advanceTimersByTime(1_999);
    });
    expect(FakeWebSocket.instances).toHaveLength(1);
    act(() => {
      vi.advanceTimersByTime(1);
    });
    expect(FakeWebSocket.instances).toHaveLength(2);

    // Still offline: the message stays while the next redial waits longer.
    act(() => socket(1).drop(4503));
    expect(screen.getByRole("status")).toHaveTextContent("This session isn't running right now.");
    act(() => {
      vi.advanceTimersByTime(3_999);
    });
    expect(FakeWebSocket.instances).toHaveLength(2);

    // The runner is back.
    act(() => {
      vi.advanceTimersByTime(1);
    });
    await goLiveOn(2);
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("dials again at once on Retry while the session isn't running", async () => {
    vi.useFakeTimers();
    render(<ChromeBrowserPane conversationId="conv_1" />);

    act(() => socket().drop(4503));
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));

    expect(FakeWebSocket.instances).toHaveLength(2);
    expect(screen.getByRole("status")).toHaveTextContent("Connecting to the Chrome browser…");
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });

  it("asks for a host update when an older runner closes before ready", async () => {
    vi.useFakeTimers();
    render(<ChromeBrowserPane conversationId="conv_1" />);

    act(() => socket().closed(1000));
    act(() => {
      vi.advanceTimersByTime(120_000);
    });

    expect(screen.getByRole("status")).toHaveTextContent(
      "This session's host needs an update to show its Chrome browser.",
    );
    expect(FakeWebSocket.instances).toHaveLength(1);
  });

  it("dials once without the host's key after reaching the wrong replica", async () => {
    vi.mocked(isDatabricksWorkspace).mockReturnValue(true);
    vi.mocked(isHostRoutingEnabled).mockReturnValue(true);
    setSessionHost("conv_routed", "host-a");
    try {
      render(<ChromeBrowserPane conversationId="conv_routed" />);
      expect(socket(0).url).toContain("omnigent_slice_key=host-a");

      act(() => socket(0).drop(4400));

      expect(FakeWebSocket.instances).toHaveLength(2);
      expect(socket(1).url).not.toContain("host-a");

      // The keyless dial reaches the wrong replica too: stop rather than redial.
      vi.useFakeTimers();
      act(() => socket(1).drop(4400));
      act(() => {
        vi.advanceTimersByTime(120_000);
      });
      expect(FakeWebSocket.instances).toHaveLength(2);
      expect(screen.getByRole("status")).toHaveTextContent(
        "Can't reach this session's host from here.",
      );
    } finally {
      clearHostKeyless("host-a");
      setSessionHost("conv_routed", null);
    }
  });

  it("dials again after the stream drops", async () => {
    vi.useFakeTimers();
    render(<ChromeBrowserPane conversationId="conv_1" />);

    act(() => socket().drop(4502));
    expect(screen.getByRole("status")).toHaveTextContent("Reconnecting to the Chrome browser…");
    act(() => {
      vi.advanceTimersByTime(120_000);
    });

    expect(FakeWebSocket.instances).toHaveLength(2);
  });

  it("offers to set the browser up when the page needs a signed-in profile", async () => {
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive();

    await showProfile({ status: "needs_setup" });

    expect(screen.getByRole("status")).toHaveTextContent(
      "This browser needs to be signed in to open this page.",
    );
    expect(screen.getByText(/Agents in your sessions will be able to use/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Set up browser" }));

    await waitFor(() => expect(startChromeBrowserSetup).toHaveBeenCalledWith("conv_1"));
    expect(
      await screen.findByText("Finish signing in in the Chrome window on this session's host."),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Cancel" })).toBeEnabled();

    await showProfile({ status: "ready" });
    expect(screen.queryByRole("region", { name: "Browser setup" })).toBeNull();
  });

  it.each([
    [
      "setting_up",
      "Finish signing in in the Chrome window on test-laptop.",
      "Finish signing in in the Chrome window on test-laptop.",
    ],
    ["setting_up", undefined, "Browser setup is running on this session's host."],
    ["setup_failed", "Setup timed out.", "Setup timed out."],
    ["setup_failed", undefined, "Browser setup didn't finish."],
  ])("shows %s with the host's message %s", async (status, message, expected) => {
    // An owner gets the setup card; a view-only viewer gets these texts.
    render(<ChromeBrowserPane conversationId="conv_1" readOnly />);
    await goLive(true);

    await act(async () => {
      socket().receiveJson({ type: "profile", status, ...(message ? { message } : {}) });
    });

    expect(screen.getByRole("status")).toHaveTextContent(expected);
  });

  it("forgets the profile status when it reconnects", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive();
    await act(async () => {
      socket().receiveJson({ type: "profile", status: "needs_setup" });
    });

    act(() => socket().drop(4502));
    act(() => {
      vi.advanceTimersByTime(120_000);
    });
    // A runner too old to send profile messages leaves the page uncovered.
    await goLiveOn(1);

    expect(screen.queryByRole("status")).toBeNull();
  });

  // The runner reports the page's profile with its first state, before it says ready.
  it.each([
    [{ status: "needs_setup" }, "This browser needs to be signed in to open this page."],
    [{ status: "setup_failed", message: "Setup timed out." }, "Setup timed out."],
  ])("keeps a %o profile sent before ready", async (profile, text) => {
    render(<ChromeBrowserPane conversationId="conv_1" />);

    await act(async () => {
      socket().receiveJson(STATE);
      socket().receiveJson({ type: "profile", ...profile });
      socket().receiveJson({ type: "ready", read_only: false });
    });

    expect(screen.getByRole("region", { name: "Browser sign-in" })).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent(text);
  });

  it("puts the card away for this page on Not now, and shows it again on another", async () => {
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive();
    await showProfile({ status: "needs_setup" });

    fireEvent.click(screen.getByRole("button", { name: "Not now" }));
    expect(screen.queryByRole("button", { name: "Set up browser" })).toBeNull();

    await act(async () => {
      socket().receiveJson({ ...STATE, url: "https://sso.example.com/other" });
    });
    expect(screen.getByRole("button", { name: "Set up browser" })).toBeInTheDocument();
  });

  it("shows the host's message while setup runs, and cancels it", async () => {
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive();

    await showProfile({
      status: "setting_up",
      message: "Finish signing in in the Chrome window on test-laptop.",
      started_by_session: "conv_1",
    });

    expect(screen.getByRole("status")).toHaveTextContent(
      "Finish signing in in the Chrome window on test-laptop.",
    );
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(cancelChromeBrowserSetup).toHaveBeenCalledWith("conv_1"));
  });

  it("tells other sessions which session started the setup", async () => {
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive();

    await showProfile({ status: "setting_up", started_by_session: "conv_2" });

    expect(screen.getByRole("status")).toHaveTextContent(
      "Browser setup is running (started from Check on-call schedule).",
    );
    expect(screen.queryByRole("button", { name: "Cancel" })).toBeNull();
  });

  it("treats the setting-up close as setup running, and keeps attaching until it ends", async () => {
    vi.useFakeTimers();
    render(<ChromeBrowserPane conversationId="conv_1" />);

    // A bare setting-up close says nothing of who started setup, so it offers no Cancel.
    act(() => socket().drop(4409));
    expect(screen.getByRole("status")).toHaveTextContent(
      "Browser setup is running (started from another session).",
    );
    expect(screen.queryByRole("button", { name: "Cancel" })).toBeNull();

    for (let tries = 1; tries <= 5; tries += 1) {
      act(() => {
        vi.advanceTimersByTime(2_000);
      });
      expect(FakeWebSocket.instances).toHaveLength(tries + 1);
      act(() => {
        if (tries === 1) {
          socket(tries).receiveJson({
            type: "profile",
            status: "setting_up",
            message: "Finish signing in in the Chrome window on test-laptop.",
            started_by_session: "conv_1",
          });
        }
        socket(tries).drop(4409);
      });
    }
    expect(screen.getByRole("status")).toHaveTextContent(
      "Finish signing in in the Chrome window on test-laptop.",
    );
    expect(screen.queryByText(/Reconnecting/)).toBeNull();

    // Setup ended, but the host never comes back: two plain drops still read as setup,
    // each retried after 2 s; the third reconnects with the usual backoff.
    for (const tries of [6, 7]) {
      act(() => {
        vi.advanceTimersByTime(2_000);
      });
      act(() => socket(tries).drop(4502));
      expect(screen.getByRole("region", { name: "Browser setup" })).toBeInTheDocument();
    }
    act(() => {
      vi.advanceTimersByTime(1_999);
    });
    expect(FakeWebSocket.instances).toHaveLength(8);
    act(() => {
      vi.advanceTimersByTime(1);
    });
    expect(FakeWebSocket.instances).toHaveLength(9);
    act(() => socket(8).drop(4502));
    expect(screen.getByRole("status")).toHaveTextContent("Reconnecting to the Chrome browser…");
    expect(screen.queryByRole("region", { name: "Browser setup" })).toBeNull();
    // The usual first backoff is at most 250 ms, well before setup's 2 s.
    act(() => {
      vi.advanceTimersByTime(250);
    });
    expect(FakeWebSocket.instances).toHaveLength(10);
  });

  it("reopens the page the user asked for once setup signs the browser in", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    // Before setup the profile has never finished one; the host still says running
    // for a moment after the tabs come back.
    // Baseline idle; running/error answers exhaust polling; a later check reports completion.
    vi.mocked(getChromeBrowserSetup)
      .mockResolvedValueOnce({ status: "idle" })
      .mockResolvedValueOnce({ status: "running", startedBySession: "conv_1" })
      .mockResolvedValueOnce({ status: "error", error: "Couldn't reach the server. Try again." })
      .mockResolvedValueOnce({ status: "running", startedBySession: "conv_1" })
      .mockResolvedValueOnce({ status: "running", startedBySession: "conv_1" })
      .mockResolvedValueOnce({ status: "running", startedBySession: "conv_1" })
      .mockResolvedValue({ status: "idle", setupCompletedAt: "2026-12-03T10:00:00+00:00" });
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive();
    typeAddress("wiki.example.com");
    // Chrome shows the bare host with a trailing slash, then the site bounces to sign-in.
    await act(async () => {
      socket().receiveJson({ ...STATE, url: "https://wiki.example.com/" });
      socket().receiveJson({ ...STATE, url: "https://sso.example.com/signin" });
    });
    await showProfile({ status: "needs_setup" });

    fireEvent.click(screen.getByRole("button", { name: "Set up browser" }));
    await screen.findByRole("button", { name: "Cancel" });
    // Setup stops the host's Chrome, so the stream drops before attaches get 4409.
    act(() => socket().drop(4502));
    expect(screen.queryByText(/Reconnecting/)).toBeNull();
    expect(screen.getByRole("button", { name: "Cancel" })).toBeInTheDocument();
    act(() => {
      vi.advanceTimersByTime(2_000);
    });
    act(() => socket(1).drop(4409));
    act(() => {
      vi.advanceTimersByTime(2_000);
    });
    await act(async () => {
      socket(2).receiveJson({ type: "ready", read_only: false });
      socket(2).receiveJson({ ...STATE, url: "https://sso.example.com/signin" });
      socket(2).receiveJson({ type: "profile", status: "ready" });
    });

    // Five checks a second apart, none with an answer: nothing reopens yet.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5_000);
    });
    expect(getChromeBrowserSetup).toHaveBeenCalledTimes(6);
    expect(socket(2).sentOfType("navigate")).toEqual([]);

    // A later ready profile asks again, and this time setup has signed the browser in.
    await act(async () => {
      socket(2).receiveJson({ type: "profile", status: "ready" });
    });
    await waitFor(() =>
      expect(socket(2).sentOfType("navigate")).toEqual([
        { type: "navigate", url: "https://wiki.example.com/" },
      ]),
    );
    expect(getChromeBrowserSetup).toHaveBeenCalledTimes(7);
    expect(screen.getByText("The browser is signed in. Opening your page again.")).toBeVisible();
  });

  it("doesn't reopen a typed page the user had already moved on from", async () => {
    vi.mocked(getChromeBrowserSetup)
      .mockResolvedValueOnce({ status: "idle" })
      .mockResolvedValue({ status: "idle", setupCompletedAt: "2026-12-03T10:00:00+00:00" });
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive();
    typeAddress("intranet.example.com");
    await act(async () => {
      socket().receiveJson({ ...STATE, url: "https://intranet.example.com/" });
      // A link to a protected app, which bounced to sign-in.
      socket().receiveJson({ ...STATE, url: "https://app.example.com/" });
      socket().receiveJson({ ...STATE, url: "https://sso.example.com/signin" });
    });
    await showProfile({ status: "needs_setup" });

    fireEvent.click(screen.getByRole("button", { name: "Set up browser" }));
    await screen.findByRole("button", { name: "Cancel" });
    await showProfile({ status: "ready" });

    await screen.findByText("The browser is signed in.");
    expect(socket().sentOfType("navigate")).toEqual([
      { type: "navigate", url: "https://intranet.example.com/" },
    ]);
  });

  it("doesn't call it signed in when the host's last completed setup is unchanged", async () => {
    vi.mocked(getChromeBrowserSetup).mockResolvedValue({
      status: "idle",
      setupCompletedAt: "2026-01-01T00:00:00+00:00",
    });
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive();
    typeAddress("wiki.example.com");
    await showProfile({ status: "needs_setup" });
    fireEvent.click(screen.getByRole("button", { name: "Set up browser" }));
    await screen.findByRole("button", { name: "Cancel" });

    await showProfile({ status: "ready" });

    await waitFor(() => expect(getChromeBrowserSetup).toHaveBeenCalledTimes(2));
    expect(socket().sentOfType("navigate")).toEqual([
      { type: "navigate", url: "https://wiki.example.com/" },
    ]);
    expect(screen.queryByText(/The browser is signed in/)).toBeNull();
  });

  it.each([
    [
      "follows a link on the page",
      async () => {
        fireEvent.mouseDown(screen.getByRole("application"), { button: 0, buttons: 1 });
      },
      [],
    ],
    [
      "opens a chat link in this tab",
      async () => act(() => queueChromeBrowserLink("conv_1", "https://news.example.com/")),
      [{ type: "navigate", url: "https://news.example.com/" }],
    ],
    [
      "opens Draw",
      async () => {
        await openDrawOnFrame();
        expect(screen.getByTestId("draw-layer")).toBeInTheDocument();
      },
      [],
    ],
  ])(
    "keeps the page when the user %s while setup's result is on its way",
    async (_how, moveOn, more) => {
      let answerCompletion: (result: {
        status: "idle";
        setupCompletedAt: string;
      }) => void = () => {};
      vi.mocked(getChromeBrowserSetup)
        .mockResolvedValueOnce({ status: "idle" })
        .mockReturnValueOnce(
          new Promise((resolve) => {
            answerCompletion = resolve;
          }),
        );
      render(<ChromeBrowserPane conversationId="conv_1" />);
      await goLive();
      typeAddress("wiki.example.com");
      await act(async () => {
        socket().receiveJson({ ...STATE, url: "https://sso.example.com/signin" });
      });
      await showProfile({ status: "needs_setup" });
      fireEvent.click(screen.getByRole("button", { name: "Set up browser" }));
      await screen.findByRole("button", { name: "Cancel" });
      await showProfile({ status: "ready" });

      // The card is gone, so the user moves on before the host answers.
      await moveOn();
      await act(async () => {
        answerCompletion({ status: "idle", setupCompletedAt: "2026-12-03T10:00:00+00:00" });
      });

      await screen.findByText("The browser is signed in.");
      expect(socket().sentOfType("navigate")).toEqual([
        { type: "navigate", url: "https://wiki.example.com/" },
        ...more,
      ]);
    },
  );

  it("drops a setup result that answers after the pane moved to another session", async () => {
    let answerCompletion: (result: { status: "idle"; setupCompletedAt: string }) => void = () => {};
    vi.mocked(getChromeBrowserSetup)
      .mockResolvedValueOnce({ status: "idle" })
      .mockReturnValueOnce(
        new Promise((resolve) => {
          answerCompletion = resolve;
        }),
      );
    const { rerender } = render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive();
    typeAddress("wiki.example.com");
    await showProfile({ status: "needs_setup" });
    fireEvent.click(screen.getByRole("button", { name: "Set up browser" }));
    await screen.findByRole("button", { name: "Cancel" });
    await showProfile({ status: "ready" });

    rerender(<ChromeBrowserPane conversationId="conv_3" />);
    await goLiveOn(1);
    await act(async () => {
      answerCompletion({ status: "idle", setupCompletedAt: "2026-12-03T10:00:00+00:00" });
    });

    expect(socket(1).sentOfType("navigate")).toEqual([]);
    expect(screen.queryByText(/The browser is signed in/)).toBeNull();
  });

  it("drops a setup call that answers after the pane moved to another session", async () => {
    let answerBaseline: (result: { status: "idle" }) => void = () => {};
    vi.mocked(getChromeBrowserSetup).mockReturnValueOnce(
      new Promise((resolve) => {
        answerBaseline = resolve;
      }),
    );
    const { rerender } = render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive();
    await showProfile({ status: "needs_setup" });
    fireEvent.click(screen.getByRole("button", { name: "Set up browser" }));

    rerender(<ChromeBrowserPane conversationId="conv_3" />);
    await act(async () => {
      answerBaseline({ status: "idle" });
    });

    expect(startChromeBrowserSetup).not.toHaveBeenCalled();
  });

  it("stops page input while a card covers it, and moves focus to the card", async () => {
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive();
    const page = screen.getByRole("application");
    page.focus();

    await showProfile({ status: "needs_setup" });

    expect(screen.getByRole("region", { name: "Browser sign-in" })).toHaveFocus();
    fireEvent.keyDown(page, { key: "a", code: "KeyA", keyCode: 65 });
    fireEvent.mouseDown(page, { clientX: 330, clientY: 220, button: 0, buttons: 1 });
    expect(socket().sentOfType("key")).toEqual([]);
    expect(socket().sentOfType("mouse")).toEqual([]);
    expect(screen.queryByRole("application")).toBeNull();
  });

  it("does not reopen the page when setup didn't sign the browser in", async () => {
    vi.mocked(getChromeBrowserSetup)
      .mockResolvedValueOnce({ status: "idle" })
      .mockResolvedValue({ status: "failed" });
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive();
    typeAddress("wiki.example.com");
    await showProfile({ status: "needs_setup" });
    fireEvent.click(screen.getByRole("button", { name: "Set up browser" }));
    await screen.findByRole("button", { name: "Cancel" });
    vi.mocked(startChromeBrowserSetup).mockClear();

    await showProfile({ status: "setup_failed", message: "Browser setup was cancelled." });

    await waitFor(() => expect(getChromeBrowserSetup).toHaveBeenCalledTimes(2));
    expect(socket().sentOfType("navigate")).toEqual([
      { type: "navigate", url: "https://wiki.example.com/" },
    ]);
    expect(screen.getByRole("status")).toHaveTextContent("Browser setup was cancelled.");
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(startChromeBrowserSetup).toHaveBeenCalledWith("conv_1"));
  });

  it("says when the host is too old for setup, and stops offering it", async () => {
    vi.mocked(startChromeBrowserSetup).mockResolvedValue({
      status: "not_supported",
      error: "This session's host is too old to set up the Chrome browser. Update it.",
    });
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive();
    await showProfile({ status: "needs_setup" });

    fireEvent.click(screen.getByRole("button", { name: "Set up browser" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "This host's Omnigent is too old to set up the browser.",
    );
    expect(screen.queryByRole("button", { name: "Set up browser" })).toBeNull();
  });

  it("offers neither setup nor reset on a server without the setup routes", async () => {
    serverHasSetup = false;
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive();
    await showProfile({ status: "needs_setup" });

    expect(screen.getByRole("alert")).toHaveTextContent(
      "This server's Omnigent is too old to set up the browser.",
    );
    expect(screen.queryByRole("button", { name: "Set up browser" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Browser menu" })).toBeNull();
  });

  it("shows why setup couldn't start", async () => {
    vi.mocked(startChromeBrowserSetup).mockResolvedValue({
      status: "rate_limited",
      error: "Browser setup was started 3 times in 10 minutes. Try again later.",
    });
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive();
    await showProfile({ status: "needs_setup" });

    fireEvent.click(screen.getByRole("button", { name: "Set up browser" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("3 times in 10 minutes");
    expect(screen.getByRole("button", { name: "Set up browser" })).toBeEnabled();
  });

  it("resets the browser from its menu after confirming", async () => {
    const user = userEvent.setup();
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive();

    await user.click(screen.getByRole("button", { name: "Browser menu" }));
    await user.click(screen.getByRole("menuitem", { name: "Reset browser…" }));
    expect(
      screen.getByRole("dialog", { name: "Sign this browser out and delete its profile?" }),
    ).toBeInTheDocument();
    expect(resetChromeBrowser).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Reset browser" }));

    expect(resetChromeBrowser).toHaveBeenCalledWith("conv_1");
    expect(
      await screen.findByText("The browser was signed out and its profile deleted."),
    ).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("closes the reset confirmation when the pane moves to another session", async () => {
    const user = userEvent.setup();
    const { rerender } = render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive();
    await user.click(screen.getByRole("button", { name: "Browser menu" }));
    await user.click(screen.getByRole("menuitem", { name: "Reset browser…" }));

    rerender(<ChromeBrowserPane conversationId="conv_3" />);
    await goLiveOn(1);

    expect(screen.queryByRole("dialog")).toBeNull();
    expect(resetChromeBrowser).not.toHaveBeenCalled();
  });

  it("keeps a reset still answering for one session out of the next session's confirmation", async () => {
    let answerReset: (result: { status: "ok" }) => void = () => {};
    vi.mocked(resetChromeBrowser).mockReturnValueOnce(
      new Promise((resolve) => {
        answerReset = resolve;
      }),
    );
    const user = userEvent.setup();
    const { rerender } = render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive();
    await user.click(screen.getByRole("button", { name: "Browser menu" }));
    await user.click(screen.getByRole("menuitem", { name: "Reset browser…" }));
    await user.click(screen.getByRole("button", { name: "Reset browser" }));
    expect(resetChromeBrowser).toHaveBeenCalledWith("conv_1");

    rerender(<ChromeBrowserPane conversationId="conv_3" />);
    await goLiveOn(1);
    await user.click(screen.getByRole("button", { name: "Browser menu" }));
    await user.click(screen.getByRole("menuitem", { name: "Reset browser…" }));
    const dialog = screen.getByRole("dialog", {
      name: "Sign this browser out and delete its profile?",
    });
    expect(within(dialog).getByRole("button", { name: "Cancel" })).toBeEnabled();
    expect(within(dialog).getByRole("button", { name: "Reset browser" })).toBeEnabled();

    await act(async () => {
      answerReset({ status: "ok" });
    });

    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(screen.queryByText("The browser was signed out and its profile deleted.")).toBeNull();
  });

  it("says why the browser couldn't be reset", async () => {
    vi.mocked(resetChromeBrowser).mockResolvedValue({
      status: "busy",
      error: "Browser setup is running on this host. Try again when it ends.",
    });
    const user = userEvent.setup();
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive();
    await user.click(screen.getByRole("button", { name: "Browser menu" }));
    await user.click(screen.getByRole("menuitem", { name: "Reset browser…" }));
    await user.click(screen.getByRole("button", { name: "Reset browser" }));

    expect(
      await screen.findByText("Browser setup is running on this host. Try again when it ends."),
    ).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("offers Add sign-ins… only when the session's host can open a sign-in window", async () => {
    const user = userEvent.setup();
    const { unmount } = render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive();
    await waitFor(() => expect(chromeBrowserMenuOptions).toHaveBeenCalledWith("conv_1"));

    await user.click(screen.getByRole("button", { name: "Browser menu" }));
    expect(screen.queryByRole("menuitem", { name: "Add sign-ins…" })).toBeNull();
    expect(screen.getByRole("menuitem", { name: "Reset browser…" })).toBeInTheDocument();
    unmount();

    vi.mocked(chromeBrowserMenuOptions).mockResolvedValue(SIGN_IN_ONLY);
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLiveOn(1);
    await user.click(await screen.findByRole("button", { name: "Browser menu" }));
    expect(await screen.findByRole("menuitem", { name: "Add sign-ins…" })).toBeInTheDocument();
  });

  it("doesn't ask a view-only viewer's host whether it can sign in", async () => {
    vi.mocked(chromeBrowserMenuOptions).mockResolvedValue(SIGN_IN_ONLY);
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive(true);

    expect(chromeBrowserMenuOptions).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: "Browser menu" })).toBeNull();
  });

  it("signs the browser in at the start page chosen in the dialog", async () => {
    vi.mocked(chromeBrowserMenuOptions).mockResolvedValue(SIGN_IN_ONLY);
    const user = userEvent.setup();
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive();
    await user.click(screen.getByRole("button", { name: "Browser menu" }));
    await user.click(await screen.findByRole("menuitem", { name: "Add sign-ins…" }));

    const dialog = screen.getByRole("dialog", { name: "Add sign-ins" });
    // The one way to add sign-ins still shows as a choice, picked.
    const choices = within(dialog).getByRole("radiogroup", { name: "How to add sign-ins" });
    const windowChoice = within(choices).getByRole("radio", { name: "Sign in in a Chrome window" });
    expect(within(choices).getAllByRole("radio")).toHaveLength(1);
    expect(windowChoice).toBeChecked();
    expect(windowChoice).toHaveAccessibleDescription(
      "For work-account sign-in, or sites you're not signed in to yet.",
    );
    const field = within(dialog).getByRole("textbox", { name: "Start page" });
    expect(field).toHaveValue("https://example.com/");
    expect(dialog).toHaveTextContent(
      "Every agent on this host can use this sign-in and act as that account.",
    );
    expect(within(dialog).queryByRole("checkbox")).toBeNull();

    await user.clear(field);
    await user.type(field, "sso.example.com");
    await user.click(within(dialog).getByRole("button", { name: "Open sign-in window" }));
    expect(within(dialog).getByRole("alert")).toHaveTextContent(
      "Enter an http:// or https:// address.",
    );
    expect(startChromeBrowserSetup).not.toHaveBeenCalled();

    await user.clear(field);
    await user.type(field, "https://sso.example.com/start");
    await user.click(within(dialog).getByRole("button", { name: "Open sign-in window" }));

    expect(startChromeBrowserSetup).toHaveBeenCalledWith("conv_1", "https://sso.example.com/start");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await showProfile({
      status: "setting_up",
      started_by_session: "conv_1",
      close_when_done: true,
    });
    expect(screen.getByText("Close the Chrome window when you're done.")).toBeInTheDocument();
  });

  it("keeps the sign-in dialog open with the reason the host refused", async () => {
    vi.mocked(chromeBrowserMenuOptions).mockResolvedValue(SIGN_IN_ONLY);
    vi.mocked(startChromeBrowserSetup).mockResolvedValue({
      status: "rate_limited",
      error: "Browser setup was started 3 times in 10 minutes. Try again later.",
    });
    const user = userEvent.setup();
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive();
    await user.click(screen.getByRole("button", { name: "Browser menu" }));
    await user.click(await screen.findByRole("menuitem", { name: "Add sign-ins…" }));
    await user.click(screen.getByRole("button", { name: "Open sign-in window" }));

    const dialog = screen.getByRole("dialog", { name: "Add sign-ins" });
    expect(await within(dialog).findByRole("alert")).toHaveTextContent("3 times in 10 minutes");
    expect(within(dialog).getByRole("button", { name: "Open sign-in window" })).toBeEnabled();
  });

  it("shows why a sign-in from the dialog failed, and tries again at the same start page", async () => {
    vi.mocked(chromeBrowserMenuOptions).mockResolvedValue(SIGN_IN_ONLY);
    vi.mocked(getChromeBrowserSetup)
      .mockResolvedValueOnce({ status: "idle" })
      .mockResolvedValueOnce({
        status: "failed",
        error: "Browser setup stopped: the Chrome window closed before sign-in ended.",
      })
      .mockResolvedValue({ status: "idle" });
    const user = userEvent.setup();
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive();
    await user.click(screen.getByRole("button", { name: "Browser menu" }));
    await user.click(await screen.findByRole("menuitem", { name: "Add sign-ins…" }));
    const field = screen.getByRole("textbox", { name: "Start page" });
    await user.clear(field);
    await user.type(field, "https://sso.example.com/start");
    await user.click(screen.getByRole("button", { name: "Open sign-in window" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    // Without a profile setup setting the runner reports the page as ready once setup ends.
    await showProfile({ status: "ready" });

    expect(
      await screen.findByText(
        "Browser setup stopped: the Chrome window closed before sign-in ended.",
      ),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(startChromeBrowserSetup).toHaveBeenCalledTimes(2));
    expect(vi.mocked(startChromeBrowserSetup).mock.calls[1]).toEqual([
      "conv_1",
      "https://sso.example.com/start",
    ]);
    expect(
      screen.queryByText("Browser setup stopped: the Chrome window closed before sign-in ended."),
    ).toBeNull();
    expect(screen.getByRole("button", { name: "Cancel" })).toBeInTheDocument();
  });

  it("asks again on reconnect when the first sign-in availability check got no answer", async () => {
    vi.mocked(chromeBrowserMenuOptions).mockResolvedValueOnce(null).mockResolvedValue(SIGN_IN_ONLY);
    vi.useFakeTimers();
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive();
    expect(chromeBrowserMenuOptions).toHaveBeenCalledTimes(1);

    // The host restarts with the tab open: the stream drops and comes back.
    act(() => socket(0).drop(1006));
    act(() => {
      vi.advanceTimersByTime(120_000);
    });
    await goLiveOn(1);
    vi.useRealTimers();

    await waitFor(() => expect(chromeBrowserMenuOptions).toHaveBeenCalledTimes(2));
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Browser menu" }));
    expect(await screen.findByRole("menuitem", { name: "Add sign-ins…" })).toBeInTheDocument();
  });

  it("shows the close-the-window steps as soon as a chosen-page setup starts", async () => {
    vi.mocked(chromeBrowserMenuOptions).mockResolvedValue(SIGN_IN_ONLY);
    vi.mocked(startChromeBrowserSetup).mockResolvedValue({
      status: "started",
      closeWhenDone: true,
    });
    const user = userEvent.setup();
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive();
    await user.click(screen.getByRole("button", { name: "Browser menu" }));
    await user.click(await screen.findByRole("menuitem", { name: "Add sign-ins…" }));
    await user.click(screen.getByRole("button", { name: "Open sign-in window" }));

    // Before the runner's own setting-up message arrives.
    expect(
      await screen.findByText("Close the Chrome window when you're done."),
    ).toBeInTheDocument();
  });

  it("drops a chosen-page failure once another setup runs", async () => {
    vi.mocked(chromeBrowserMenuOptions).mockResolvedValue(SIGN_IN_ONLY);
    const failed = {
      status: "failed" as const,
      error: "Browser setup stopped: the Chrome window closed before sign-in ended.",
    };
    vi.mocked(getChromeBrowserSetup)
      .mockResolvedValueOnce({ status: "idle" })
      .mockResolvedValueOnce(failed)
      .mockResolvedValue({ status: "idle" });
    const user = userEvent.setup();
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive();
    await user.click(screen.getByRole("button", { name: "Browser menu" }));
    await user.click(await screen.findByRole("menuitem", { name: "Add sign-ins…" }));
    await user.click(screen.getByRole("button", { name: "Open sign-in window" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await showProfile({ status: "ready" });
    expect(await screen.findByText(failed.error)).toBeInTheDocument();

    // Another session's setup runs and then fails on a page that needs signing in.
    await showProfile({ status: "setting_up", started_by_session: "conv_2" });
    await showProfile({ status: "setup_failed", message: "Browser setup was cancelled." });
    expect(screen.queryByText(failed.error)).toBeNull();
    await user.click(screen.getByRole("button", { name: "Try again" }));
    // Try again runs the host's own setup, not the earlier chosen page.
    await waitFor(() => expect(startChromeBrowserSetup).toHaveBeenCalledTimes(2));
    expect(vi.mocked(startChromeBrowserSetup).mock.calls[1]).toEqual(["conv_1"]);
  });

  it("clears a chosen-page failure when the browser is reset", async () => {
    vi.mocked(chromeBrowserMenuOptions).mockResolvedValue(SIGN_IN_ONLY);
    vi.mocked(getChromeBrowserSetup)
      .mockResolvedValueOnce({ status: "idle" })
      .mockResolvedValueOnce({ status: "failed", error: "Browser setup was cancelled." })
      .mockResolvedValue({ status: "idle" });
    const user = userEvent.setup();
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive();
    await user.click(screen.getByRole("button", { name: "Browser menu" }));
    await user.click(await screen.findByRole("menuitem", { name: "Add sign-ins…" }));
    await user.click(screen.getByRole("button", { name: "Open sign-in window" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await showProfile({ status: "ready" });
    expect(await screen.findByText("Browser setup was cancelled.")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Browser menu" }));
    await user.click(screen.getByRole("menuitem", { name: "Reset browser…" }));
    await user.click(screen.getByRole("button", { name: "Reset browser" }));

    expect(
      await screen.findByText("The browser was signed out and its profile deleted."),
    ).toBeInTheDocument();
    expect(screen.queryByText("Browser setup was cancelled.")).toBeNull();
    expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
  });

  it("hides the browser menu while the session isn't running", async () => {
    render(<ChromeBrowserPane conversationId="conv_1" />);
    act(() => socket().drop(4503));

    expect(screen.queryByRole("button", { name: "Browser menu" })).toBeNull();
  });

  it("offers no reset or setup to a view-only viewer", async () => {
    render(<ChromeBrowserPane conversationId="conv_1" readOnly />);
    await goLive(true);
    await showProfile({ status: "needs_setup" });

    expect(screen.queryByRole("button", { name: "Browser menu" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Set up browser" })).toBeNull();
    expect(screen.getByRole("status")).toHaveTextContent(
      "This browser needs to be signed in to open this page.",
    );

    // While setup runs, a view-only viewer sees that it runs, with no Cancel.
    vi.useFakeTimers();
    act(() => socket().drop(4409));
    expect(screen.getByRole("status")).toHaveTextContent(
      "Browser setup is running on this session's host.",
    );
    expect(screen.queryByRole("button", { name: "Cancel" })).toBeNull();
  });

  it("offers no reset when the server makes an owner's pane view-only", async () => {
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive(true);

    expect(screen.queryByRole("button", { name: "Browser menu" })).toBeNull();
  });

  describe("a page opened here from a link", () => {
    beforeEach(() => {
      openElsewhere.mockReset().mockReturnValue(true);
    });

    it("opens once the browser is live", async () => {
      queueChromeBrowserLink("conv_1", "https://wiki.example.com/page");
      render(<ChromeBrowserPane conversationId="conv_1" />);
      expect(socket().sentOfType("navigate")).toEqual([]);

      await goLive();

      expect(socket().sentOfType("navigate")).toEqual([
        { type: "navigate", url: "https://wiki.example.com/page" },
      ]);
      expect(openElsewhere).not.toHaveBeenCalled();
    });

    it("opens a page queued while the tab was off screen once it is back and live", async () => {
      const { rerender } = render(<ChromeBrowserPane conversationId="conv_1" />);
      await goLive();
      rerender(<ChromeBrowserPane conversationId="conv_1" active={false} />);

      act(() => queueChromeBrowserLink("conv_1", "https://wiki.example.com/page"));
      rerender(<ChromeBrowserPane conversationId="conv_1" />);
      await goLiveOn(1);

      expect(socket(0).sentOfType("navigate")).toEqual([]);
      expect(socket(1).sentOfType("navigate")).toEqual([
        { type: "navigate", url: "https://wiki.example.com/page" },
      ]);
      expect(openElsewhere).not.toHaveBeenCalled();
    });

    it("opens a page queued while the tab is already live", async () => {
      render(<ChromeBrowserPane conversationId="conv_1" />);
      await goLive();

      act(() => queueChromeBrowserLink("conv_1", "https://wiki.example.com/other"));

      expect(socket().sentOfType("navigate")).toEqual([
        { type: "navigate", url: "https://wiki.example.com/other" },
      ]);
    });

    it.each([
      ["the viewer isn't the owner", 4403],
      ["the session's runner is offline", 4503],
      ["browser setup is running", 4409],
    ])("goes to another browser when %s", (_reason, code) => {
      vi.useFakeTimers();
      queueChromeBrowserLink("conv_1", "https://wiki.example.com/page");
      render(<ChromeBrowserPane conversationId="conv_1" />);

      act(() => socket().drop(code));

      expect(openElsewhere).toHaveBeenCalledWith("conv_1", "https://wiki.example.com/page");
      expect(screen.getByText(/opened in another browser/)).toBeInTheDocument();
    });

    it("goes to another browser when the host can't be reached from here", () => {
      vi.mocked(isDatabricksWorkspace).mockReturnValue(true);
      queueChromeBrowserLink("conv_1", "https://wiki.example.com/page");
      render(<ChromeBrowserPane conversationId="conv_1" />);

      act(() => socket().drop(4400));
      expect(openElsewhere).not.toHaveBeenCalled();
      act(() => socket(1).drop(4400));

      expect(openElsewhere).toHaveBeenCalledWith("conv_1", "https://wiki.example.com/page");
    });

    it("goes to another browser when the page needs a sign-in, and keeps the card", async () => {
      queueChromeBrowserLink("conv_1", "https://wiki.example.com/page");
      render(<ChromeBrowserPane conversationId="conv_1" />);
      await goLive();

      await showProfile({ status: "needs_setup" });

      expect(openElsewhere).toHaveBeenCalledWith("conv_1", "https://wiki.example.com/page");
      expect(screen.getByRole("button", { name: "Set up browser" })).toBeInTheDocument();
    });

    it("goes to another browser when the tab isn't live in time", () => {
      vi.useFakeTimers();
      queueChromeBrowserLink("conv_1", "https://wiki.example.com/page");
      render(<ChromeBrowserPane conversationId="conv_1" />);

      act(() => {
        vi.advanceTimersByTime(10_000);
      });

      expect(openElsewhere).toHaveBeenCalledWith("conv_1", "https://wiki.example.com/page");
    });

    it("offers a link in a plain browser, where nothing else can open it", () => {
      vi.useFakeTimers();
      openElsewhere.mockReturnValue(false);
      queueChromeBrowserLink("conv_1", "https://wiki.example.com/page");
      render(<ChromeBrowserPane conversationId="conv_1" />);

      act(() => socket().drop(4403));

      expect(screen.getByRole("link", { name: "Open it in a new tab" })).toHaveAttribute(
        "href",
        "https://wiki.example.com/page",
      );
    });
  });

  const COPY_AND_SIGN_IN = { signIn: true, copySignIns: true };
  const COPY_ONLY = { signIn: false, copySignIns: true };
  const PREVIEW = {
    status: "ok" as const,
    copied: 0,
    domains: ["example.com", "docs.example.org"],
    domainsCopied: [],
    domainsWithoutCookies: [],
    domainsRejected: [],
    skipped: 0,
    sourceProfile: "Work",
  };
  const NOTHING_COPIED = {
    copied: 0,
    domains: [],
    domainsCopied: [],
    domainsWithoutCookies: [],
    domainsRejected: [],
    skipped: 0,
  };

  async function openAddSignIns(user: ReturnType<typeof userEvent.setup>) {
    await user.click(screen.getByRole("button", { name: "Browser menu" }));
    await user.click(await screen.findByRole("menuitem", { name: "Add sign-ins…" }));
    return screen.findByRole("dialog", { name: "Add sign-ins" });
  }

  it("closes Draw when a copy of sign-ins covers the page", async () => {
    vi.mocked(chromeBrowserMenuOptions).mockResolvedValue(COPY_ONLY);
    vi.mocked(previewCopySignIns).mockResolvedValue(PREVIEW);
    vi.mocked(copySignIns).mockImplementation(() => new Promise(() => {}));
    const user = userEvent.setup();
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive();
    await openDrawOnFrame();
    expect(screen.getByTestId("draw-layer")).toBeInTheDocument();

    const dialog = await openAddSignIns(user);
    await within(dialog).findByText("example.com");
    vi.useFakeTimers();
    await act(async () => {
      fireEvent.click(within(dialog).getByRole("button", { name: "Copy from my Chrome" }));
    });

    expect(screen.getByRole("region", { name: "Copying cookies" })).toBeInTheDocument();
    expect(screen.getByTestId("draw-layer")).toBeInTheDocument();
    act(() => {
      vi.advanceTimersByTime(PAGE_AWAY_GRACE_MS);
    });
    expect(screen.queryByTestId("draw-layer")).toBeNull();
  });

  it("offers Copy from my Chrome first and recommended in Add sign-ins…", async () => {
    vi.mocked(chromeBrowserMenuOptions).mockResolvedValue(COPY_AND_SIGN_IN);
    vi.mocked(previewCopySignIns).mockResolvedValue(PREVIEW);
    const user = userEvent.setup();
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive();
    await user.click(screen.getByRole("button", { name: "Browser menu" }));
    expect(screen.queryByRole("menuitem", { name: /Copy sign-ins/ })).toBeNull();
    await user.click(await screen.findByRole("menuitem", { name: "Add sign-ins…" }));
    const dialog = await screen.findByRole("dialog", { name: "Add sign-ins" });

    const choices = within(dialog).getAllByRole("radio");
    expect(choices).toHaveLength(2);
    expect(choices[0]).toBeChecked();
    expect(choices[0]).toHaveAccessibleName("Copy from my Chrome Recommended");
    expect(choices[0]).toHaveAccessibleDescription("Use the sites you're already signed in to.");
    expect(choices[1]).toHaveAccessibleName("Sign in in a Chrome window");
    expect(previewCopySignIns).toHaveBeenCalledWith("conv_1");
    await user.click(choices[1]);
    expect(within(dialog).getByRole("textbox", { name: "Start page" })).toBeInTheDocument();
  });

  it("keeps the Add sign-ins title and buttons in view while its body scrolls", async () => {
    vi.mocked(chromeBrowserMenuOptions).mockResolvedValue(COPY_AND_SIGN_IN);
    vi.mocked(previewCopySignIns).mockResolvedValue(PREVIEW);
    const user = userEvent.setup();
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive();
    const dialog = await openAddSignIns(user);
    const copy = await within(dialog).findByRole("button", { name: "Copy from my Chrome" });

    // jsdom has no layout, so this pins the structure a short window relies on: the dialog is
    // capped to the viewport, the title sits outside the scrolling body, the buttons are pinned.
    expect(dialog).toHaveClass("max-h-[85dvh]", "overflow-hidden");
    const body = dialog.querySelector("[data-dialog-body]");
    expect(body).toHaveClass("overflow-y-auto", "min-h-0");
    const title = within(dialog).getByRole("heading", { name: "Add sign-ins" });
    expect(body?.contains(title)).toBe(false);
    expect(
      body?.contains(screen.getByText("Every agent on this host can use these sign-ins.")),
    ).toBe(true);
    expect(copy.closest("[data-slot=dialog-footer]")).toHaveClass("sticky", "bottom-0");

    await user.click(within(dialog).getAllByRole("radio")[1]);
    const open = within(dialog).getByRole("button", { name: "Open sign-in window" });
    expect(open.closest("[data-slot=dialog-footer]")).toHaveClass("sticky", "bottom-0");
  });

  it("shows Add sign-ins… with only the copy on a host that can't open a window", async () => {
    vi.mocked(chromeBrowserMenuOptions).mockResolvedValue(COPY_ONLY);
    vi.mocked(previewCopySignIns).mockResolvedValue(PREVIEW);
    const user = userEvent.setup();
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive();
    const dialog = await openAddSignIns(user);

    expect(within(dialog).getAllByRole("radio")).toHaveLength(1);
    expect(within(dialog).queryByRole("textbox", { name: "Start page" })).toBeNull();
  });

  it("copies the host's sites, edited for this copy, and reports what was copied", async () => {
    vi.mocked(chromeBrowserMenuOptions).mockResolvedValue(COPY_AND_SIGN_IN);
    vi.mocked(previewCopySignIns).mockResolvedValue(PREVIEW);
    let finish: (result: Awaited<ReturnType<typeof copySignIns>>) => void = () => {};
    vi.mocked(copySignIns).mockImplementation(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    );
    const user = userEvent.setup();
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive();
    const dialog = await openAddSignIns(user);

    expect(await within(dialog).findByText("example.com")).toBeInTheDocument();
    expect(dialog).toHaveTextContent("Filled in from this host's profile setup.");
    expect(dialog).toHaveTextContent("From Google Chrome, profile Work (the one you used last)");
    expect(dialog).toHaveTextContent('may use "Chrome Safe Storage" in your Keychain');
    expect(dialog).toHaveTextContent("Chrome's cookies and saved passwords");
    expect(dialog).toHaveTextContent("Always Allow would let any script that program runs");
    expect(dialog).toHaveTextContent("any program or user on this computer can read the cookies");
    expect(dialog).toHaveTextContent("Every agent on this host can use these sign-ins.");
    await user.click(within(dialog).getByRole("button", { name: "Remove docs.example.org" }));
    const field = within(dialog).getByRole("textbox", { name: "Sites" });
    await user.type(field, "https://Mail.Example.net/inbox?x=1{Enter}");
    expect(within(dialog).getByText("mail.example.net")).toBeInTheDocument();
    await user.type(field, "*.example.com{Enter}");
    expect(within(dialog).getByRole("alert")).toHaveTextContent("Enter a site like example.com");
    await user.clear(field);
    await user.click(within(dialog).getByRole("button", { name: "Copy from my Chrome" }));

    expect(copySignIns).toHaveBeenCalledWith("conv_1", ["example.com", "mail.example.net"]);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(screen.getByRole("region", { name: "Copying cookies" })).toBeInTheDocument();
    // A reset now would take the profile from under the copy.
    await user.click(screen.getByRole("button", { name: "Browser menu" }));
    expect(screen.getByRole("menuitem", { name: "Reset browser…" })).toHaveAttribute(
      "aria-disabled",
      "true",
    );
    await user.keyboard("{Escape}");

    await act(async () =>
      finish({
        status: "ok",
        copied: 18,
        domains: ["example.com", "mail.example.net", "absent.example"],
        domainsCopied: ["example.com", "mail.example.net"],
        domainsWithoutCookies: ["absent.example"],
        domainsRejected: ["mail.example.net"],
        skipped: 2,
        sourceProfile: "Work",
      }),
    );
    expect(screen.queryByRole("region", { name: "Copying cookies" })).toBeNull();
    const banner = screen.getByText("Copied 18 cookies for 2 of 3 sites.").parentElement;
    expect(banner).toHaveTextContent("No cookies for absent.example in your Chrome.");
    expect(banner).toHaveTextContent("Chrome didn't accept some cookies for mail.example.net.");
    expect(banner).toHaveTextContent("2 cookies couldn't be read and were skipped.");
    await user.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(screen.queryByText(/Copied 18 cookies/)).toBeNull();
  });

  it("starts with no sites and suggests the current page's site when the host lists none", async () => {
    vi.mocked(chromeBrowserMenuOptions).mockResolvedValue(COPY_AND_SIGN_IN);
    vi.mocked(previewCopySignIns).mockResolvedValue({ ...PREVIEW, domains: [] });
    vi.mocked(copySignIns).mockResolvedValue({
      status: "ok",
      ...NOTHING_COPIED,
      copied: 1,
      domains: ["example.com"],
      domainsCopied: ["example.com"],
    });
    const user = userEvent.setup();
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive();
    const dialog = await openAddSignIns(user);

    const copy = await within(dialog).findByRole("button", { name: "Copy from my Chrome" });
    expect(copy).toBeDisabled();
    expect(dialog).toHaveTextContent("No sites are set for this host. Suggested: example.com");
    await user.click(within(dialog).getByRole("button", { name: "example.com" }));
    expect(copy).toBeEnabled();
    await user.click(copy);

    expect(copySignIns).toHaveBeenCalledWith("conv_1", ["example.com"]);
    expect(await screen.findByText("Copied 1 cookie for 1 site.")).toBeInTheDocument();
  });

  it("explains a host that can't copy and points to the Chrome window choice", async () => {
    vi.mocked(chromeBrowserMenuOptions).mockResolvedValue(COPY_AND_SIGN_IN);
    vi.mocked(previewCopySignIns).mockResolvedValue({
      status: "refused",
      reason: "unsupported_platform",
      error: "Copying from your Chrome works only on macOS hosts for now.",
      ...NOTHING_COPIED,
    });
    const user = userEvent.setup();
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive();
    const dialog = await openAddSignIns(user);

    expect(await within(dialog).findByRole("alert")).toHaveTextContent(
      "Copying from your Chrome isn't supported on this host yet",
    );
    expect(within(dialog).queryByRole("button", { name: "Copy from my Chrome" })).toBeNull();
    await user.click(within(dialog).getByRole("button", { name: "Sign in in a Chrome window" }));
    expect(within(dialog).getByRole("textbox", { name: "Start page" })).toBeInTheDocument();
  });

  it("shows a refused copy with OK and a way to sign in in a Chrome window", async () => {
    vi.mocked(chromeBrowserMenuOptions).mockResolvedValue(COPY_AND_SIGN_IN);
    vi.mocked(previewCopySignIns).mockResolvedValue(PREVIEW);
    vi.mocked(copySignIns).mockResolvedValue({
      status: "refused",
      reason: "keychain_denied",
      error: "macOS didn't let the host read Chrome's saved sign-ins.",
      ...NOTHING_COPIED,
    });
    const user = userEvent.setup();
    render(<ChromeBrowserPane conversationId="conv_1" />);
    await goLive();
    const dialog = await openAddSignIns(user);
    await user.click(await within(dialog).findByRole("button", { name: "Copy from my Chrome" }));

    const refused = await screen.findByRole("region", { name: "Cookies weren't copied" });
    expect(refused).toHaveTextContent("macOS didn't share Chrome's cookie key");
    await user.click(within(refused).getByRole("button", { name: "Sign in in a Chrome window" }));
    const again = await screen.findByRole("dialog", { name: "Add sign-ins" });
    expect(within(again).getByRole("textbox", { name: "Start page" })).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Cookies weren't copied" })).toBeNull();
  });

  it("holds no connection while it is off screen", () => {
    render(<ChromeBrowserPane conversationId="conv_1" active={false} />);
    expect(FakeWebSocket.instances).toHaveLength(0);
  });
});

describe("ChromeBrowserPane with Chrome tabs in the workspace rail", () => {
  const TABS = [
    { id: "t1", title: "Home", url: "https://example.com/" },
    { id: "t2", title: "Docs", url: "https://example.org/" },
  ];
  // What the host has answered of the new tabs asked for, by request id.
  let answers: { opened: Record<string, string>; failed: string[] } = { opened: {}, failed: [] };
  const stateOn = (tabId: string, tabs = TABS) => ({
    ...STATE,
    url: tabs.find((tab) => tab.id === tabId)?.url ?? "",
    tab_id: tabId,
    tabs,
    opened_requests: { ...answers.opened },
    failed_requests: [...answers.failed],
  });
  const NEW_TAB = { id: "t3", title: "about:blank", url: "about:blank" };
  /** A host that answers new tabs by request, in *generation* of the session's tabs. */
  const ready = (generation = "g1") => ({
    type: "ready",
    read_only: false,
    tab_controls: true,
    tab_requests: true,
    tabs_generation: generation,
  });
  /** Every new tab the pane sent, on any connection, oldest first. */
  const newTabsSent = () => FakeWebSocket.instances.flatMap((each) => each.sentOfType("new_tab"));
  /** The host opened the *index*th new tab sent as *tabId*, or none for it. */
  const answer = (index: number, tabId: string | null) => {
    const requestId = String(newTabsSent()[index]?.request_id);
    if (tabId === null) answers.failed.push(requestId);
    else answers.opened[requestId] = tabId;
  };
  const urlsOf = (sent: { url?: unknown }[]) => sent.map((message) => message.url);

  beforeEach(() => {
    localStorage.clear();
    resetChromeBrowserTabsForTests();
    answers = { opened: {}, failed: [] };
  });
  afterEach(() => {
    resetChromeBrowserTabsForTests();
    resetDesignTools();
    localStorage.clear();
  });

  function renderWithRail(props: Partial<ChromeBrowserPaneProps> = {}) {
    const onTabsChange = vi.fn();
    const onNewTabsDropped = vi.fn();
    const pane = (next: Partial<ChromeBrowserPaneProps>) => (
      <ChromeBrowserPane
        conversationId="conv_1"
        onTabsChange={onTabsChange}
        onNewTabsDropped={onNewTabsDropped}
        {...props}
        {...next}
      />
    );
    const view = render(pane({}));
    return {
      onTabsChange,
      onNewTabsDropped,
      rerender: (next: Partial<ChromeBrowserPaneProps>) => view.rerender(pane(next)),
    };
  }

  async function connect(index = 0, readyMessage: Record<string, unknown> = ready(), tabId = "t1") {
    await act(async () => {
      // The host sends its first state before ready.
      socket(index).receiveJson(stateOn(tabId));
      socket(index).receiveJson({ type: "ready", read_only: false, ...readyMessage });
    });
  }
  const receive = (message: unknown, index = 0) =>
    act(async () => socket(index).receiveJson(message));

  it("tells the rail the tabs once the host says it opens and closes them", async () => {
    const { onTabsChange } = renderWithRail();
    await receive(stateOn("t1"));
    expect(onTabsChange).not.toHaveBeenCalled();

    await receive(ready());
    await receive({ ...stateOn("t1"), title: "Home again" });

    const requests = { opened: {}, failed: [] };
    const reported = {
      tabs: TABS,
      shownTabId: "t1",
      tabControls: true,
      tabsGeneration: "g1",
      requests,
    };
    expect(onTabsChange.mock.calls.map(([report]) => report)).toEqual([
      { ...reported, firstOfConnection: true },
      { ...reported, firstOfConnection: false },
    ]);
    // The rail lists the tabs, so the pane's picker is gone.
    expect(screen.queryByRole("combobox", { name: "Browser tab" })).toBeNull();
  });

  it("sends each new pick once, even of a tab picked before", async () => {
    const { rerender } = renderWithRail({ pickedTabId: "t2" });
    await connect();
    expect(socket().sentOfType("select_tab")).toEqual([{ type: "select_tab", id: "t2" }]);
    await receive({ ...stateOn("t1"), title: "Home again" });
    expect(socket().sentOfType("select_tab")).toHaveLength(1);

    // The host shows it and the rail lets the pick go; after another tab, it is picked again.
    await receive(stateOn("t2"));
    rerender({ pickedTabId: null });
    await receive(stateOn("t1"));
    rerender({ pickedTabId: "t2" });
    expect(
      socket()
        .sentOfType("select_tab")
        .map((message) => message.id),
    ).toEqual(["t2", "t2"]);
  });

  it("sends the closes the rail recorded, once per connection unless the host refused one", async () => {
    vi.useFakeTimers();
    writeSessionWorkspaceState("conv_1", { closingChromeBrowserTabs: ["t2"] });
    renderWithRail();
    await connect();
    act(() => queueChromeBrowserClose("conv_1", "t2"));
    expect(socket().sentOfType("close_tab")).toEqual([{ type: "close_tab", id: "t2" }]);

    // Refused: closing it again asks again.
    await receive({
      type: "notice",
      message: "The browser didn't accept that. Try again.",
      failed_tab_action: "close_tab",
      tab_id: "t2",
    });
    act(() => queueChromeBrowserClose("conv_1", "t2"));
    expect(socket().sentOfType("close_tab")).toHaveLength(2);

    // A new connection asks again for a close the host never carried out.
    act(() => socket(0).drop(4502));
    act(() => {
      vi.advanceTimersByTime(120_000);
    });
    await connect(1);
    expect(socket(1).sentOfType("close_tab")).toEqual([{ type: "close_tab", id: "t2" }]);
  });

  it("opens a queued new tab once live, and passes on the host's answer", async () => {
    const { onTabsChange } = renderWithRail();
    act(() => queueChromeBrowserNewTab("conv_1", undefined, "r1", { userAsked: true }));
    expect(socket().sentOfType("new_tab")).toEqual([]);

    await connect();

    expect(socket().sentOfType("new_tab")).toEqual([{ type: "new_tab", request_id: "r1" }]);
    const address = screen.getByRole("textbox", { name: "Address bar" });
    expect(address).toHaveValue("");
    expect(address).toHaveFocus();
    answers.opened.r1 = "t3";
    await receive(stateOn("t3", [...TABS, NEW_TAB]));
    expect(onTabsChange).toHaveBeenLastCalledWith(
      expect.objectContaining({ requests: { opened: { r1: "t3" }, failed: [] } }),
    );
  });

  it.each([
    ["doesn't say it opens tabs", { tab_requests: true }],
    ["opens tabs but doesn't answer them by request", { tab_controls: true }],
  ])(
    "keeps its picker and drops the rail's new tabs for a host that %s",
    async (_case, readyMessage) => {
      const { onTabsChange, onNewTabsDropped } = renderWithRail();
      act(() => queueChromeBrowserNewTab("conv_1", undefined, "r1"));
      await connect(0, readyMessage);

      expect(onTabsChange).toHaveBeenLastCalledWith(
        expect.objectContaining({ tabControls: false }),
      );
      expect(screen.getByRole("combobox", { name: "Browser tab" })).toBeInTheDocument();
      expect(socket().sentOfType("new_tab")).toEqual([]);
      expect(onNewTabsDropped).toHaveBeenCalledTimes(1);
    },
  );

  it("keeps the rail's new tabs through a dropped stream and while off screen", async () => {
    vi.useFakeTimers();
    const { onNewTabsDropped, rerender } = renderWithRail();
    await connect();
    act(() => socket(0).drop(4502));
    act(() => queueChromeBrowserNewTab("conv_1", undefined, "r1"));
    expect(socket(0).sentOfType("new_tab")).toEqual([]);

    act(() => {
      vi.advanceTimersByTime(120_000);
    });
    await connect(1);
    expect(socket(1).sentOfType("new_tab")).toEqual([{ type: "new_tab", request_id: "r1" }]);

    rerender({ active: false });
    act(() => queueChromeBrowserNewTab("conv_1", "https://example.org/", "r2"));
    rerender({ active: true });
    await connect(2);
    expect(socket(2).sentOfType("new_tab")).toEqual([
      { type: "new_tab", url: "https://example.org/", request_id: "r2" },
    ]);
    expect(onNewTabsDropped).not.toHaveBeenCalled();
  });

  it.each(["queued", "sent"])(
    "tells the rail once it stops dialing, with its new tabs %s",
    async (phase) => {
      vi.useFakeTimers();
      const { onNewTabsDropped } = renderWithRail();
      if (phase === "sent") {
        await connect();
        act(() => queueChromeBrowserNewTab("conv_1", undefined, "r1"));
        expect(socket(0).sentOfType("new_tab")).toHaveLength(1);
        act(() => socket(0).drop(4502));
        act(() => {
          vi.advanceTimersByTime(120_000);
        });
      } else {
        act(() => queueChromeBrowserNewTab("conv_1", undefined, "r1"));
      }

      act(() => socket(phase === "sent" ? 1 : 0).closed(4404));

      expect(takeChromeBrowserNewTabs("conv_1")).toEqual([]);
      expect(onNewTabsDropped).toHaveBeenCalledTimes(1);
    },
  );

  describe("with the rail's state", () => {
    let rail: ReturnType<typeof useChromeBrowserTab> | null = null;
    function Rail({ shown = true, id = "conv_1" }: { shown?: boolean; id?: string }) {
      rail = useChromeBrowserTab(id);
      return rail.open && shown ? (
        // Keyed by session, as the workspace mounts it.
        <ChromeBrowserPane
          key={id}
          conversationId={id}
          pickedTabId={rail.pickedTabId}
          onTabsChange={rail.applyReport}
          onNewTabsDropped={rail.dropOpening}
          onNewTabSent={rail.markNewTabSent}
        />
      ) : null;
    }
    const railTabs = () => rail?.tabs?.map((tab) => tab.id);

    it("shows a new tab asked for while hidden once the host opens it, not the old one", async () => {
      writeSessionWorkspaceState("conv_1", { chromeBrowserOpen: true, chromeBrowserTabs: TABS });
      const view = render(<Rail shown={false} />);
      act(() => rail?.openTab());
      act(() => rail?.openTab());
      // Asked twice with no pane to send it: one new tab, shown in the rail meanwhile.
      expect(rail?.opening).toHaveLength(1);
      expect(rail?.selectedOpeningKey).not.toBeNull();
      expect(FakeWebSocket.instances).toHaveLength(0);

      view.rerender(<Rail />);
      await connect();
      expect(socket().sentOfType("new_tab")).toEqual([
        { type: "new_tab", request_id: expect.any(String) },
      ]);
      await receive({ ...stateOn("t1"), title: "Home again" });
      // Listed before the host says it opened it: still opening.
      await receive({ ...stateOn("t1", [...TABS, NEW_TAB]), title: "Home again" });
      expect(rail?.opening).toHaveLength(1);
      answer(0, "t3");
      await receive(stateOn("t3", [...TABS, NEW_TAB]));

      expect(rail?.selectedTabId).toBe("t3");
      expect(rail?.opening).toEqual([]);
      expect(socket().sentOfType("select_tab")).toEqual([]);
    });

    it("finishes closing the last shown tab across a session round trip", async () => {
      writeSessionWorkspaceState("conv_1", {
        chromeBrowserOpen: true,
        chromeBrowserTabs: [TABS[0]],
      });
      writeSessionWorkspaceState("conv_2", { chromeBrowserOpen: true, chromeBrowserTabs: TABS });
      const view = render(<Rail id="conv_1" />);
      await act(async () => {
        socket().receiveJson(stateOn("t1", [TABS[0]]));
        socket().receiveJson(ready());
      });
      act(() => rail?.close("t1", { whileShown: true }));
      expect(socket().sentOfType("close_tab")).toEqual([{ type: "close_tab", id: "t1" }]);

      view.rerender(<Rail id="conv_2" />);
      view.rerender(<Rail id="conv_1" />);
      expect(rail?.open).toBe(true);
      const last = FakeWebSocket.instances.length - 1;
      await act(async () => {
        socket(last).receiveJson(
          stateOn("b1", [{ id: "b1", title: "about:blank", url: "about:blank" }]),
        );
        socket(last).receiveJson(ready());
      });

      expect(rail?.open).toBe(false);
    });

    it("closes the last tab on screen once the host replaces it, and brings it back if refused", async () => {
      writeSessionWorkspaceState("conv_1", {
        chromeBrowserOpen: true,
        chromeBrowserTabs: [TABS[0]],
      });
      render(<Rail />);
      await act(async () => {
        socket().receiveJson(stateOn("t1", [TABS[0]]));
        socket().receiveJson(ready());
      });

      act(() => rail?.close("t1", { whileShown: true }));
      expect(socket().sentOfType("close_tab")).toEqual([{ type: "close_tab", id: "t1" }]);
      await receive({
        type: "notice",
        message: "The browser didn't accept that. Try again.",
        failed_tab_action: "close_tab",
        tab_id: "t1",
      });
      expect(railTabs()).toEqual(["t1"]);
      expect(rail?.open).toBe(true);

      act(() => rail?.close("t1", { whileShown: true }));
      await receive(stateOn("b1", [{ id: "b1", title: "about:blank", url: "about:blank" }]));
      expect(rail?.open).toBe(false);
      expect(screen.queryByRole("textbox", { name: "Address bar" })).toBeNull();
    });

    it.each(["the host's late answer", "the wait running out"])(
      "keeps a tab reopened right after the last one closed, despite %s",
      async (ending) => {
        vi.useFakeTimers();
        writeSessionWorkspaceState("conv_1", {
          chromeBrowserOpen: true,
          chromeBrowserTabs: [TABS[0]],
        });
        render(<Rail />);
        await act(async () => {
          socket().receiveJson(stateOn("t1", [TABS[0]]));
          socket().receiveJson(ready());
        });
        act(() => rail?.close("t1", { whileShown: true }));
        act(() => rail?.openTab({ url: "https://example.com/" }));

        if (ending === "the wait running out") {
          act(() => {
            vi.advanceTimersByTime(60_000);
          });
        } else {
          await receive(stateOn("b1", [{ id: "b1", title: "about:blank", url: "about:blank" }]));
        }

        expect(rail?.open).toBe(true);
        expect(rail?.opening).toHaveLength(1);
        expect(screen.getByRole("textbox", { name: "Address bar" })).toBeInTheDocument();
      },
    );

    it("holds what the rail asks while Draw is open, and sends it once Draw closes", async () => {
      writeSessionWorkspaceState("conv_1", { chromeBrowserOpen: true, chromeBrowserTabs: TABS });
      render(<Rail />);
      await connect();
      await openDrawOnFrame();
      expect(isChromeBrowserDrawing("conv_1")).toBe(true);

      // Asked meanwhile, as by an agent's or another part of the app's request.
      act(() => rail?.openTab({ url: "https://example.net/" }));
      act(() => rail?.select("t2"));
      act(() => rail?.close("t1"));
      await receive({ ...stateOn("t1"), title: "Home again" });
      expect(socket().sentOfType("select_tab")).toEqual([]);
      expect(socket().sentOfType("new_tab")).toEqual([]);
      expect(socket().sentOfType("close_tab")).toEqual([]);

      act(() => closeTool(chromeBrowserDesignTabId("conv_1")));

      expect(socket().sentOfType("select_tab")).toEqual([{ type: "select_tab", id: "t2" }]);
      expect(urlsOf(socket().sentOfType("new_tab"))).toEqual(["https://example.net/"]);
      expect(socket().sentOfType("close_tab")).toEqual([{ type: "close_tab", id: "t1" }]);
    });

    it("waits for the reconnect's first state when ready arrives first", async () => {
      vi.useFakeTimers();
      writeSessionWorkspaceState("conv_1", { chromeBrowserOpen: true, chromeBrowserTabs: TABS });
      render(<Rail />);
      await connect();
      act(() => rail?.select("t2"));
      expect(socket(0).sentOfType("select_tab")).toHaveLength(1);

      // Chrome restarted; the host says ready before it could read the new tab's state.
      act(() => socket(0).drop(4502));
      act(() => {
        vi.advanceTimersByTime(120_000);
      });
      await receive(ready("g2"), 1);
      // The last connection's tabs are no word on this one's: nothing is decided or sent.
      expect(railTabs()).toEqual(["t1", "t2"]);
      expect(socket(1).sentOfType("select_tab")).toEqual([]);
      expect(socket(1).sentOfType("new_tab")).toEqual([]);

      const b9 = { id: "b9", title: "about:blank", url: "about:blank" };
      await receive(stateOn("b9", [b9]), 1);

      // The saved pages are gone with the old Chrome, so they are reopened.
      expect(urlsOf(socket(1).sentOfType("new_tab"))).toEqual([
        "https://example.com/",
        "https://example.org/",
      ]);
      expect(socket(1).sentOfType("select_tab")).toEqual([]);
    });

    it("reopens the saved pages when the host has none of them, as after a Stop", async () => {
      writeSessionWorkspaceState("conv_1", {
        chromeBrowserOpen: true,
        chromeBrowserTabs: TABS,
        shownChromeBrowserTab: "t2",
      });
      render(<Rail />);
      const blank = { id: "b0", title: "about:blank", url: "about:blank" };
      await act(async () => {
        socket().receiveJson(stateOn("b0", [blank]));
        socket().receiveJson(ready());
      });

      expect(urlsOf(socket().sentOfType("new_tab"))).toEqual([
        "https://example.com/",
        "https://example.org/",
      ]);
      expect(rail?.opening.map((tab) => tab.title)).toEqual(["Home", "Docs"]);
      // The host's own blank tab stays until a page is back in its place.
      expect(socket().sentOfType("close_tab")).toEqual([]);

      const n1 = { id: "n1", title: "Home", url: "https://example.com/" };
      const n2 = { id: "n2", title: "Docs", url: "https://example.org/" };
      answer(0, "n1");
      await receive(stateOn("n1", [blank, n1]));
      expect(socket().sentOfType("close_tab")).toEqual([{ type: "close_tab", id: "b0" }]);
      answer(1, "n2");
      await receive(stateOn("n2", [n1, n2]));

      expect(railTabs()).toEqual(["n1", "n2"]);
      // The page shown before the Stop is shown again.
      expect(rail?.selectedTabId).toBe("n2");
      expect(rail?.opening).toEqual([]);
    });

    it("settles a new tab sent before the stream dropped by the tab the host has now", async () => {
      vi.useFakeTimers();
      writeSessionWorkspaceState("conv_1", { chromeBrowserOpen: true, chromeBrowserTabs: TABS });
      render(<Rail />);
      await connect();
      const results: unknown[] = [];
      act(() => rail?.openTab({}, (result) => results.push(result)));
      expect(socket(0).sentOfType("new_tab")).toHaveLength(1);

      act(() => socket(0).drop(4502));
      act(() => {
        vi.advanceTimersByTime(120_000);
      });
      answer(0, "t3");
      await act(async () => {
        socket(1).receiveJson(stateOn("t1", [...TABS, NEW_TAB]));
        socket(1).receiveJson(ready());
      });

      // Not sent again: the host opened it before the drop.
      expect(socket(1).sentOfType("new_tab")).toEqual([]);
      expect(results).toEqual([{ ok: true }]);
      expect(rail?.opening).toEqual([]);
      expect(rail?.pickedTabId).toBe("t3");
      expect(socket(1).sentOfType("select_tab")).toEqual([{ type: "select_tab", id: "t3" }]);
    });

    it.each(["typing in the chat", "typing an address"])(
      "asks again for a new tab after a reconnect without moving the user, %s",
      async (where) => {
        vi.useFakeTimers();
        writeSessionWorkspaceState("conv_1", { chromeBrowserOpen: true, chromeBrowserTabs: TABS });
        render(<Rail />);
        await connect();
        act(() => rail?.openTab());
        // The user's own New tab starts at an empty address bar that takes the first keys.
        const address = screen.getByRole("textbox", { name: "Address bar" });
        expect(address).toHaveValue("");
        expect(address).toHaveFocus();
        const chat = document.createElement("textarea");
        document.body.append(chat);
        if (where === "typing in the chat") act(() => chat.focus());
        else fireEvent.change(address, { target: { value: "example.net/dra" } });

        // The stream drops before the host answers, so the reconnect asks again.
        act(() => socket(0).drop(4502));
        act(() => {
          vi.advanceTimersByTime(120_000);
        });
        await connect(1);

        expect(socket(1).sentOfType("new_tab")).toEqual(socket(0).sentOfType("new_tab"));
        if (where === "typing in the chat") {
          expect(chat).toHaveFocus();
        } else {
          expect(address).toHaveFocus();
          expect(address).toHaveValue("example.net/dra");
        }
        chat.remove();
      },
    );

    it("asks again for a blank tab asked for before Chrome restarted, not taking Chrome's own", async () => {
      vi.useFakeTimers();
      writeSessionWorkspaceState("conv_1", { chromeBrowserOpen: true, chromeBrowserTabs: TABS });
      render(<Rail />);
      await connect();
      const results: unknown[] = [];
      act(() => rail?.openTab({}, (result) => results.push(result)));

      act(() => socket(0).drop(4502));
      act(() => {
        vi.advanceTimersByTime(120_000);
      });
      const b9 = { id: "b9", title: "about:blank", url: "about:blank" };
      await act(async () => {
        socket(1).receiveJson(stateOn("b9", [b9]));
        socket(1).receiveJson(ready("g2"));
      });
      expect(results).toEqual([]);
      expect(socket(1).sentOfType("new_tab")[0]).toEqual(newTabsSent()[0]);
      // Chrome's blank tab stands in for the remembered pages, which close it once back.
      expect(urlsOf(newTabsSent())).toEqual([
        undefined,
        undefined,
        "https://example.com/",
        "https://example.org/",
      ]);
      answer(2, "n1");
      await receive(
        stateOn("n1", [b9, { id: "n1", title: "Home", url: "https://example.com/" }]),
        1,
      );
      expect(socket(1).sentOfType("close_tab")).toEqual([{ type: "close_tab", id: "b9" }]);

      // Every answer in, the new tab the user asked for is the one shown, not a restored page.
      const n1 = { id: "n1", title: "Home", url: "https://example.com/" };
      const n2 = { id: "n2", title: "Docs", url: "https://example.org/" };
      const u1 = { id: "u1", title: "about:blank", url: "about:blank" };
      answer(0, "u1");
      answer(3, "n2");
      await receive(stateOn("n2", [n1, n2, u1]), 1);
      expect(results).toEqual([{ ok: true }]);
      expect(rail?.selectedTabId).toBe("u1");
      expect(socket(1).sentOfType("select_tab").at(-1)).toEqual({ type: "select_tab", id: "u1" });
    });

    it("shows the tab picked while the pane was hidden, though the host attaches another first", async () => {
      writeSessionWorkspaceState("conv_1", { chromeBrowserOpen: true, chromeBrowserTabs: TABS });
      const view = render(<Rail />);
      await connect();
      act(() => rail?.select("t2"));
      await receive(stateOn("t2"));
      expect(rail?.pickedTabId).toBeNull();

      // Off to another rail tab, and back by clicking the Chrome tab that was on screen.
      view.rerender(<Rail shown={false} />);
      act(() => rail?.select("t2"));
      view.rerender(<Rail />);
      // The new connection attaches the first tab.
      await connect(FakeWebSocket.instances.length - 1);

      const last = FakeWebSocket.instances.length - 1;
      expect(socket(last).sentOfType("select_tab")).toEqual([{ type: "select_tab", id: "t2" }]);
      await receive(stateOn("t2"), last);
      expect(rail?.selectedTabId).toBe("t2");
    });

    it("turns down a new tab asked for once the pane has stopped dialing", async () => {
      writeSessionWorkspaceState("conv_1", { chromeBrowserOpen: true, chromeBrowserTabs: TABS });
      render(<Rail />);
      act(() => socket().closed(4404));

      const results: unknown[] = [];
      act(() => rail?.openTab({}, (result) => results.push(result)));

      expect(results).toEqual([{ ok: false, reason: "failed" }]);
      expect(rail?.opening).toEqual([]);
      expect(takeChromeBrowserNewTabs("conv_1")).toEqual([]);
    });

    it("keeps the highlight, the page shown and Close on one tab when a new tab opens behind a pick", async () => {
      writeSessionWorkspaceState("conv_1", { chromeBrowserOpen: true, chromeBrowserTabs: TABS });
      const view = render(<Rail shown={false} />);
      act(() => rail?.openTab());
      act(() => rail?.select("t2"));

      view.rerender(<Rail />);
      await connect();
      expect(socket().sentOfType("select_tab")).toEqual([{ type: "select_tab", id: "t2" }]);
      await receive(stateOn("t2"));
      // The new tab opens and the host shows it: the pick is sent again.
      answer(0, "t3");
      await receive(stateOn("t3", [...TABS, NEW_TAB]));
      expect(socket().sentOfType("select_tab")).toEqual([
        { type: "select_tab", id: "t2" },
        { type: "select_tab", id: "t2" },
      ]);
      await receive(stateOn("t2", [...TABS, NEW_TAB]));

      expect(rail?.selectedTabId).toBe("t2");
      expect(rail?.pickedTabId).toBeNull();
      expect(railTabs()).toEqual(["t1", "t2", "t3"]);
    });

    it.each(["without", "with"])(
      "switches back when the tab on screen is picked again before an earlier pick lands, %s a report between",
      async (between) => {
        writeSessionWorkspaceState("conv_1", { chromeBrowserOpen: true, chromeBrowserTabs: TABS });
        render(<Rail />);
        await connect();

        act(() => rail?.select("t2"));
        act(() => rail?.select("t1"));
        if (between === "with") await receive({ ...stateOn("t1"), title: "Home again" });
        await receive(stateOn("t2"));

        expect(
          socket()
            .sentOfType("select_tab")
            .map((message) => message.id),
        ).toEqual(["t2", "t1"]);
        await receive(stateOn("t1"));
        expect(rail?.selectedTabId).toBe("t1");
        expect(rail?.pickedTabId).toBeNull();
      },
    );

    it("finishes a new tab asked for before switching sessions and back", async () => {
      writeSessionWorkspaceState("conv_1", { chromeBrowserOpen: true, chromeBrowserTabs: TABS });
      writeSessionWorkspaceState("conv_2", { chromeBrowserOpen: true, chromeBrowserTabs: TABS });
      const view = render(<Rail id="conv_1" />);
      await connect();
      const results: unknown[] = [];
      act(() => rail?.openTab({}, (result) => results.push(result)));
      expect(socket(0).sentOfType("new_tab")).toHaveLength(1);

      view.rerender(<Rail id="conv_2" />);
      view.rerender(<Rail id="conv_1" />);
      expect(rail?.opening).toHaveLength(1);
      const last = FakeWebSocket.instances.length - 1;
      answer(0, "t3");
      await act(async () => {
        socket(last).receiveJson(stateOn("t3", [...TABS, NEW_TAB]));
        socket(last).receiveJson(ready());
      });

      expect(results).toEqual([{ ok: true }]);
      expect(rail?.selectedTabId).toBe("t3");
    });

    it.each([
      "the stream dropped",
      "the pane gave up dialing and was opened again",
      "the page reloaded",
    ])(
      "closes the tab a new tab taken off the rail opened after %s, and nothing else",
      async (how) => {
        vi.useFakeTimers();
        writeSessionWorkspaceState("conv_1", { chromeBrowserOpen: true, chromeBrowserTabs: TABS });
        const view = render(<Rail />);
        await connect();
        act(() => rail?.openTab());
        act(() => rail?.cancelOpening(rail.opening[0].key));
        if (how === "the stream dropped") {
          act(() => socket(0).drop(4502));
          act(() => {
            vi.advanceTimersByTime(120_000);
          });
        } else if (how === "the page reloaded") {
          // Only what the session's workspace state kept survives.
          view.unmount();
          resetChromeBrowserTabsForTests();
          render(<Rail />);
        } else {
          // For good this time: the pane drops what it can't send, and is shown again later.
          act(() => socket(0).closed(4404));
          view.unmount();
          render(<Rail />);
        }
        answer(0, "t3");
        await act(async () => {
          socket(1).receiveJson(stateOn("t1", [...TABS, NEW_TAB]));
          socket(1).receiveJson(ready());
        });
        expect(socket(1).sentOfType("close_tab")).toEqual([{ type: "close_tab", id: "t3" }]);

        // A later new tab is asked for and shown, not mistaken for the one taken off.
        act(() => rail?.openTab());
        expect(socket(1).sentOfType("new_tab")).toHaveLength(1);
        const later = { id: "t4", title: "about:blank", url: "about:blank" };
        answer(1, "t4");
        await receive(stateOn("t4", [...TABS, later]), 1);

        expect(socket(1).sentOfType("close_tab")).toHaveLength(1);
        expect(rail?.selectedTabId).toBe("t4");
        expect(railTabs()).toEqual(["t1", "t2", "t4"]);
      },
    );

    it("closes the Chrome browser once closing its last tab gets no answer in time", async () => {
      vi.useFakeTimers();
      writeSessionWorkspaceState("conv_1", {
        chromeBrowserOpen: true,
        chromeBrowserTabs: [TABS[0]],
      });
      render(<Rail />);
      await act(async () => {
        socket().receiveJson(stateOn("t1", [TABS[0]]));
        socket().receiveJson(ready());
      });

      act(() => rail?.close("t1", { whileShown: true }));
      expect(rail?.open).toBe(true);
      act(() => {
        vi.advanceTimersByTime(10_000);
      });

      expect(rail?.open).toBe(false);
    });

    it("keeps remembered pages the host refused to reopen, for the next connection", async () => {
      vi.useFakeTimers();
      writeSessionWorkspaceState("conv_1", {
        chromeBrowserOpen: true,
        chromeBrowserTabs: TABS,
        shownChromeBrowserTab: "t2",
      });
      const view = render(<Rail />);
      const blank = { id: "b0", title: "about:blank", url: "about:blank" };
      await act(async () => {
        socket().receiveJson(stateOn("b0", [blank]));
        socket().receiveJson(ready());
      });
      // Home reopens; the host refuses Docs.
      const n1 = { id: "n1", title: "Home", url: "https://example.com/" };
      answer(0, "n1");
      await receive(stateOn("n1", [blank, n1]));
      answer(1, null);
      await receive({
        type: "notice",
        message: "Chrome doesn't allow showing that tab.",
        failed_tab_action: "new_tab",
      });
      await receive(stateOn("n1", [n1]));
      // Docs stays on the rail, where it can be closed, and stays remembered.
      expect(rail?.opening.map((tab) => [tab.title, tab.failed])).toEqual([["Docs", true]]);
      expect(
        readSessionWorkspaceState("conv_1").restoringChromeBrowserTabs?.map((tab) => tab.url),
      ).toEqual(["https://example.org/"]);
      // Another page opened meanwhile.
      act(() => rail?.openTab({ url: "https://example.net/" }));
      const n3 = { id: "n3", title: "Notes", url: "https://example.net/" };
      answer(2, "n3");
      await receive(stateOn("n3", [n1, n3]));

      // Chrome restarts, and the host forgets the requests with the tabs: its pages join Docs,
      // still remembered, to be reopened.
      answers = { opened: {}, failed: [] };
      act(() => socket(0).drop(4502));
      act(() => {
        vi.advanceTimersByTime(120_000);
      });
      const b9 = { id: "b9", title: "about:blank", url: "about:blank" };
      await act(async () => {
        socket(1).receiveJson(stateOn("b9", [b9]));
        socket(1).receiveJson(ready("g2"));
      });
      const retried = ["https://example.org/", "https://example.com/", "https://example.net/"];
      expect(
        socket(1)
          .sentOfType("new_tab")
          .map((message) => message.url),
      ).toEqual(retried);

      // Reloaded before any reopens, the next connection tries them again.
      view.unmount();
      resetChromeBrowserTabsForTests();
      render(<Rail />);
      await act(async () => {
        socket(2).receiveJson(stateOn("b9", [b9]));
        socket(2).receiveJson(ready("g2"));
      });
      // By the same requests, so a host that opened one meanwhile opens no second tab.
      expect(socket(2).sentOfType("new_tab")).toEqual(socket(1).sentOfType("new_tab"));
      expect(urlsOf(socket(2).sentOfType("new_tab"))).toEqual(retried);
      // A page taken off the rail while it reopens isn't tried again.
      act(() => rail?.cancelOpening(rail.opening[0].key));
      expect(
        readSessionWorkspaceState("conv_1").restoringChromeBrowserTabs?.map((tab) => tab.url),
      ).toEqual(retried.slice(1));
    });

    it.each(["dropped", "reloaded"])(
      "reopens no remembered page twice when its answer was lost (%s)",
      async (how) => {
        vi.useFakeTimers();
        writeSessionWorkspaceState("conv_1", {
          chromeBrowserOpen: true,
          chromeBrowserTabs: TABS,
          shownChromeBrowserTab: "t1",
        });
        const view = render(<Rail />);
        const blank = { id: "b0", title: "about:blank", url: "about:blank" };
        await act(async () => {
          socket().receiveJson(stateOn("b0", [blank]));
          socket().receiveJson(ready());
        });
        expect(socket(0).sentOfType("new_tab")).toHaveLength(2);

        // The host opens both, but the stream drops before it says so.
        answer(0, "n1");
        answer(1, "n2");
        act(() => socket(0).drop(4502));
        if (how === "reloaded") {
          view.unmount();
          resetChromeBrowserTabsForTests();
          render(<Rail />);
        } else {
          act(() => {
            vi.advanceTimersByTime(120_000);
          });
        }
        const n1 = { id: "n1", title: "Home", url: "https://example.com/" };
        const n2 = { id: "n2", title: "Docs", url: "https://example.org/" };
        await act(async () => {
          socket(1).receiveJson(stateOn("n2", [blank, n1, n2]));
          socket(1).receiveJson(ready());
        });

        expect(socket(1).sentOfType("new_tab")).toEqual([]);
        expect(rail?.opening).toEqual([]);
        expect(readSessionWorkspaceState("conv_1").restoringChromeBrowserTabs).toEqual([]);
        // Home was shown before the restart, though the host ended on Docs.
        expect(socket(1).sentOfType("select_tab")).toEqual([{ type: "select_tab", id: "n1" }]);
        // The host's blank tab stood in for them, and goes now they are back.
        expect(socket(1).sentOfType("close_tab")).toEqual([{ type: "close_tab", id: "b0" }]);
      },
    );

    // Home reopened in place of the host's blank tab, and Docs is still being reopened.
    async function restoreHomeWithDocsPending() {
      writeSessionWorkspaceState("conv_1", {
        chromeBrowserOpen: true,
        chromeBrowserTabs: TABS,
        shownChromeBrowserTab: "t2",
      });
      render(<Rail />);
      const blank = { id: "b0", title: "about:blank", url: "about:blank" };
      await act(async () => {
        socket().receiveJson(stateOn("b0", [blank]));
        socket().receiveJson(ready());
      });
      const n1 = { id: "n1", title: "Home", url: "https://example.com/" };
      answer(0, "n1");
      await receive(stateOn("n1", [blank, n1]));
      return n1;
    }
    const refuseNewTab = async () => {
      answer(1, null);
      await receive({
        type: "notice",
        message: "Chrome doesn't allow showing that tab.",
        failed_tab_action: "new_tab",
      });
      await receive(stateOn("n1", [{ id: "n1", title: "Home", url: "https://example.com/" }]));
    };
    const reconnect = async (tabs: { id: string; title: string; url: string }[], shown: string) => {
      act(() => socket(0).drop(4502));
      act(() => {
        vi.advanceTimersByTime(120_000);
      });
      await act(async () => {
        socket(1).receiveJson(stateOn(shown, tabs));
        socket(1).receiveJson(ready());
      });
    };

    it("lets a pick go once the host shows it, though a refused page is still remembered", async () => {
      vi.useFakeTimers();
      const n1 = await restoreHomeWithDocsPending();
      await refuseNewTab();
      const other = { id: "o1", title: "Other", url: "https://example.net/" };

      act(() => rail?.select("n1"));
      await receive(stateOn("n1", [n1, other]));
      expect(rail?.pickedTabId).toBeNull();
      // The host moves on by itself; the rail follows rather than switching back.
      await receive(stateOn("o1", [n1, other]));
      expect(rail?.selectedTabId).toBe("o1");
      await reconnect([n1, other], "o1");
      expect(socket(1).sentOfType("select_tab")).toEqual([]);
    });

    it("leaves a blank tab the user opened when retrying a page the host refused", async () => {
      vi.useFakeTimers();
      const n1 = await restoreHomeWithDocsPending();
      await refuseNewTab();
      act(() => rail?.openTab());
      const mine = { id: "u1", title: "about:blank", url: "about:blank" };
      answer(2, "u1");
      await receive(stateOn("u1", [n1, mine]));

      // The same Chrome, reconnected: Docs is tried again, and its reopening keeps the blank tab.
      await reconnect([n1, mine], "u1");
      expect(urlsOf(socket(1).sentOfType("new_tab"))).toEqual(["https://example.org/"]);
      const n2 = { id: "n2", title: "Docs", url: "https://example.org/" };
      answer(3, "n2");
      await receive(stateOn("n2", [n1, mine, n2]), 1);

      expect(socket(1).sentOfType("close_tab")).toEqual([]);
      expect(railTabs()).toEqual(["n1", "u1", "n2"]);
    });

    it("lets a refused pick go, so the rail shows the tab the host kept", async () => {
      writeSessionWorkspaceState("conv_1", { chromeBrowserOpen: true, chromeBrowserTabs: TABS });
      render(<Rail />);
      await connect();

      act(() => rail?.select("t2"));
      expect(socket().sentOfType("select_tab")).toEqual([{ type: "select_tab", id: "t2" }]);
      // A notice that isn't about the switch leaves the pick alone.
      await receive({
        type: "notice",
        message: "The page opened a dialog (alert), which was accepted.",
      });
      expect(rail?.pickedTabId).toBe("t2");
      await receive({
        type: "notice",
        message: "Chrome doesn't allow showing that tab.",
        failed_tab_action: "select_tab",
        tab_id: "t2",
      });

      expect(rail?.pickedTabId).toBeNull();
      expect(rail?.selectedTabId).toBe("t1");
    });

    it("still closes a tab when storage refuses to save the close", async () => {
      writeSessionWorkspaceState("conv_1", { chromeBrowserOpen: true, chromeBrowserTabs: TABS });
      render(<Rail />);
      await connect();
      vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
        throw new DOMException("Storage unavailable", "SecurityError");
      });

      act(() => rail?.close("t2"));

      expect(socket().sentOfType("close_tab")).toEqual([{ type: "close_tab", id: "t2" }]);
      expect(railTabs()).toEqual(["t1"]);
    });

    it("puts a tab back that the host couldn't close", async () => {
      writeSessionWorkspaceState("conv_1", { chromeBrowserOpen: true, chromeBrowserTabs: TABS });
      render(<Rail />);
      await connect();

      act(() => rail?.close("t2"));
      expect(railTabs()).toEqual(["t1"]);
      expect(socket().sentOfType("close_tab")).toEqual([{ type: "close_tab", id: "t2" }]);
      await receive({
        type: "notice",
        message: "The browser didn't accept that. Try again.",
        failed_tab_action: "close_tab",
        tab_id: "t2",
      });

      expect(railTabs()).toEqual(["t1", "t2"]);
      expect(readSessionWorkspaceState("conv_1").closingChromeBrowserTabs).toEqual([]);
    });
  });
});
