import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const rfb = vi.hoisted(() => {
  class FakeRFB extends EventTarget {
    static instances: FakeRFB[] = [];
    scaleViewport = false;
    resizeSession = true;
    viewOnly = true;
    disconnect = vi.fn();
    clipboardPasteFrom = vi.fn();
    sendKey = vi.fn();
    focus = vi.fn();
    readonly target: HTMLElement;
    readonly channel: unknown;
    readonly options: Record<string, unknown>;
    constructor(target: HTMLElement, channel: unknown, options: Record<string, unknown>) {
      super();
      this.target = target;
      this.channel = channel;
      this.options = options;
      FakeRFB.instances.push(this);
    }
  }
  return { FakeRFB };
});

vi.mock("@novnc/novnc", () => ({ default: rfb.FakeRFB }));
vi.mock("@/lib/host", () => ({
  isDatabricksWorkspace: vi.fn(() => false),
  resolveWebSocketUrl: (path: string) => `ws://server.example.test${path}`,
}));

import { DesktopPane } from "./DesktopPane";

class FakeWebSocket {
  static instances: FakeWebSocket[] = [];
  binaryType = "blob";
  readonly close = vi.fn();
  readonly url: string;
  private listeners = new Map<string, ((event: unknown) => void)[]>();
  constructor(url: string) {
    this.url = url;
    FakeWebSocket.instances.push(this);
  }
  addEventListener(type: string, listener: (event: unknown) => void) {
    this.listeners.set(type, [...(this.listeners.get(type) ?? []), listener]);
  }
  removeEventListener() {}
  drop(code: number, reason = "") {
    for (const listener of this.listeners.get("close") ?? []) listener({ code, reason });
  }
}

const HOST = "c2d81b1a6812ae1cf32221c5a2a70ba0";
const socket = () => FakeWebSocket.instances.at(-1)!;
const session = () => rfb.FakeRFB.instances.at(-1)!;

beforeEach(() => {
  FakeWebSocket.instances = [];
  rfb.FakeRFB.instances = [];
  vi.stubGlobal("WebSocket", FakeWebSocket);
  vi.useFakeTimers();
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  for (const key of ["fullscreenEnabled", "fullscreenElement", "exitFullscreen"]) {
    Reflect.deleteProperty(document, key);
  }
});

/** A connected pane with a canvas standing in for noVNC's keyboard target. */
function renderConnected() {
  render(<DesktopPane hostId={HOST} />);
  act(() => void session().dispatchEvent(new CustomEvent("connect")));
  const canvas = document.createElement("canvas");
  screen.getByTestId("desktop-pane-screen").append(canvas);
  const reachedDesktop = vi.fn();
  canvas.addEventListener("keydown", reachedDesktop);
  return { canvas, reachedDesktop };
}

/** Give the viewport and a 2:1 desktop real sizes, since jsdom lays nothing out. */
function sizeViewport(canvas: HTMLCanvasElement) {
  Object.defineProperties(screen.getByTestId("desktop-pane-viewport"), {
    clientWidth: { value: 1000 },
    clientHeight: { value: 500 },
  });
  canvas.width = 1000;
  canvas.height = 500;
}

function dispatch(target: EventTarget, event: Event): Event {
  act(() => void target.dispatchEvent(event));
  return event;
}

const spaceKey = (type: "keydown" | "keyup") =>
  new KeyboardEvent(type, { code: "Space", key: " ", bubbles: true, cancelable: true });

function pressEscape(target: HTMLElement): KeyboardEvent {
  const key = new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true });
  target.dispatchEvent(key);
  return key;
}

describe("DesktopPane", () => {
  it("dials the host's attach socket and hands it to noVNC with input and scaling on", () => {
    render(<DesktopPane hostId={HOST} />);

    expect(socket().url).toBe(
      `ws://server.example.test/v1/hosts/${HOST}/desktop/attach?omnigent_slice_key=${HOST}`,
    );
    expect(socket().binaryType).toBe("arraybuffer");
    expect(session().channel).toBe(socket());
    expect(session().options).toMatchObject({ shared: true });
    expect(session().scaleViewport).toBe(true);
    expect(session().resizeSession).toBe(false);
    expect(session().viewOnly).toBe(false);
    expect(screen.getByText(/connecting/i)).toBeTruthy();
  });

  it("hides the status once the desktop connects", () => {
    render(<DesktopPane hostId={HOST} />);
    act(() => void session().dispatchEvent(new CustomEvent("connect")));
    expect(screen.queryByText(/connecting/i)).toBeNull();
  });

  it.each([
    [4503, "", /host is offline/i],
    [4501, "", /no desktop to show/i],
    [4502, "VNC server not reachable", /VNC server not reachable/],
    [1006, "", /disconnected/i],
  ])("shows close %i with a Reconnect button", (code, reason, message) => {
    render(<DesktopPane hostId={HOST} />);
    act(() => socket().drop(code, reason));

    expect(screen.getByText(message)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /reconnect/i }));
    expect(FakeWebSocket.instances).toHaveLength(2);
  });

  it.each([4408, 4400])("redials by itself after close %i", (code) => {
    render(<DesktopPane hostId={HOST} />);
    act(() => socket().drop(code));

    expect(screen.queryByRole("button", { name: /reconnect/i })).toBeNull();
    act(() => void vi.advanceTimersByTime(60_000));
    expect(FakeWebSocket.instances).toHaveLength(2);
  });

  it("disconnects when the pane goes away, leaving no background stream", () => {
    const { unmount } = render(<DesktopPane hostId={HOST} />);
    const opened = session();

    unmount();

    expect(opened.disconnect).toHaveBeenCalled();
    act(() => void vi.advanceTimersByTime(60_000));
    expect(FakeWebSocket.instances).toHaveLength(1);
  });

  it.each([
    ["Ctrl+V", { ctrlKey: true }],
    ["Cmd+V", { metaKey: true }],
  ])("pastes the local clipboard into the desktop on %s", async (_chord, modifiers) => {
    const readText = vi.fn(async () => "copied text");
    vi.stubGlobal("navigator", { ...navigator, clipboard: { readText, writeText: vi.fn() } });
    render(<DesktopPane hostId={HOST} />);
    act(() => void session().dispatchEvent(new CustomEvent("connect")));
    const canvas = document.createElement("canvas");
    screen.getByTestId("desktop-pane-screen").append(canvas);

    const key = new KeyboardEvent("keydown", {
      key: "v",
      bubbles: true,
      cancelable: true,
      ...modifiers,
    });
    await act(async () => void canvas.dispatchEvent(key));

    expect(key.defaultPrevented).toBe(true);
    expect(session().clipboardPasteFrom).toHaveBeenCalledWith("copied text");
    // The remote gets Ctrl+V after its clipboard holds the text, whichever modifier was used.
    expect(session().sendKey.mock.calls).toEqual([
      [0xffe3, "ControlLeft", true],
      [0x76, "KeyV"],
      [0xffe3, "ControlLeft", false],
    ]);
  });

  it("fills the window without the Fullscreen API, where Esc exits instead of reaching the desktop", () => {
    const { canvas, reachedDesktop } = renderConnected();
    const pane = screen.getByTestId("desktop-pane");
    act(() => void pressEscape(canvas));
    expect(reachedDesktop).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole("button", { name: "Full screen" }));
    expect(pane.dataset.fullScreen).toBe("overlay");
    expect(session().focus).toHaveBeenCalled();

    let key!: KeyboardEvent;
    act(() => void (key = pressEscape(canvas)));
    expect(key.defaultPrevented).toBe(true);
    expect(reachedDesktop).toHaveBeenCalledTimes(1);
    expect(pane.dataset.fullScreen).toBe("off");

    act(() => void pressEscape(canvas));
    expect(reachedDesktop).toHaveBeenCalledTimes(2);
  });

  it("uses browser full screen when available and leaves it on Esc", async () => {
    let fullscreenElement: Element | null = null;
    const exitFullscreen = vi.fn(async () => {
      fullscreenElement = null;
      document.dispatchEvent(new Event("fullscreenchange"));
    });
    Object.defineProperties(document, {
      fullscreenEnabled: { configurable: true, value: true },
      fullscreenElement: { configurable: true, get: () => fullscreenElement },
      exitFullscreen: { configurable: true, value: exitFullscreen },
    });
    const { canvas, reachedDesktop } = renderConnected();
    const pane = screen.getByTestId("desktop-pane");
    pane.requestFullscreen = vi.fn(async () => {
      fullscreenElement = pane;
      document.dispatchEvent(new Event("fullscreenchange"));
    });

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Full screen" }));
    });
    expect(pane.dataset.fullScreen).toBe("native");
    expect(screen.getByRole("button", { name: /exit full screen/i })).toBeTruthy();

    await act(async () => void pressEscape(canvas));
    expect(exitFullscreen).toHaveBeenCalled();
    expect(reachedDesktop).not.toHaveBeenCalled();
    expect(pane.dataset.fullScreen).toBe("off");
  });

  it("zooms on Ctrl+scroll and pans on Space+drag without sending either to the desktop", () => {
    const { canvas, reachedDesktop } = renderConnected();
    sizeViewport(canvas);
    const zoomedRender = screen.getByTestId("desktop-pane-screen");
    const remoteWheel = vi.fn();
    const remoteMouse = vi.fn();
    canvas.addEventListener("wheel", remoteWheel);
    canvas.addEventListener("mousedown", remoteMouse);

    const wheel = dispatch(
      canvas,
      new WheelEvent("wheel", {
        deltaY: -60,
        ctrlKey: true,
        clientX: 500,
        clientY: 250,
        bubbles: true,
        cancelable: true,
      }),
    );
    expect(wheel.defaultPrevented).toBe(true);
    expect(remoteWheel).not.toHaveBeenCalled();
    expect(zoomedRender.style.width).toBe(`${Math.exp(0.5) * 100}%`);
    expect(screen.getByRole("button", { name: "Fit to pane" }).textContent).toBe("165%");

    dispatch(canvas, spaceKey("keydown"));
    dispatch(canvas, new MouseEvent("mousedown", { clientX: 500, clientY: 250, bubbles: true }));
    dispatch(canvas, new MouseEvent("mousemove", { clientX: 450, clientY: 250, bubbles: true }));
    dispatch(canvas, new MouseEvent("mouseup", { clientX: 450, clientY: 250, bubbles: true }));
    dispatch(canvas, spaceKey("keyup"));

    // Zoomed around the center, then dragged 50px left: the view moves 50px right.
    const zoomedX = 500 * Math.exp(0.5) - 500;
    expect(zoomedRender.style.transform).toContain(`translate(${-(zoomedX + 50)}px`);
    expect(remoteMouse).not.toHaveBeenCalled();
    expect(reachedDesktop).not.toHaveBeenCalled();
    expect(session().sendKey).not.toHaveBeenCalled();
  });

  it("types a tapped Space while zoomed, and passes Space straight through at fit", () => {
    const { canvas, reachedDesktop } = renderConnected();
    sizeViewport(canvas);
    fireEvent.click(screen.getByRole("button", { name: "Zoom in" }));

    dispatch(canvas, spaceKey("keydown"));
    dispatch(canvas, spaceKey("keyup"));
    expect(reachedDesktop).not.toHaveBeenCalled();
    expect(session().sendKey.mock.calls).toEqual([
      [0x20, "Space", true],
      [0x20, "Space", false],
    ]);

    fireEvent.click(screen.getByRole("button", { name: "Fit to pane" }));
    expect(screen.getByTestId("desktop-pane-screen").style.width).toBe("100%");
    dispatch(canvas, spaceKey("keydown"));
    expect(reachedDesktop).toHaveBeenCalledTimes(1);
  });

  it("zooms on a pinch, and leaves a two-finger drag at fit to scroll the desktop", () => {
    const { canvas } = renderConnected();
    sizeViewport(canvas);
    const remoteGesture = vi.fn();
    canvas.addEventListener("gesturestart", remoteGesture);
    const gesture = (type: string, detail: Record<string, number | string>) =>
      dispatch(
        canvas,
        new CustomEvent(type, { detail: { clientX: 500, clientY: 250, ...detail } }),
      );

    gesture("gesturestart", { type: "twodrag", magnitudeX: 0, magnitudeY: 0 });
    expect(remoteGesture).toHaveBeenCalledTimes(1);

    gesture("gesturestart", { type: "pinch", magnitudeX: 100, magnitudeY: 0 });
    gesture("gesturemove", { type: "pinch", magnitudeX: 200, magnitudeY: 0 });
    gesture("gestureend", { type: "pinch", magnitudeX: 200, magnitudeY: 0 });
    expect(remoteGesture).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId("desktop-pane-screen").style.width).toBe("200%");
  });

  it("gives up after repeated setups the host never completes", () => {
    render(<DesktopPane hostId={HOST} />);
    for (let attempt = 0; attempt < 3; attempt += 1) {
      act(() => socket().drop(4408));
      act(() => void vi.advanceTimersByTime(60_000));
    }

    expect(screen.getByText(/couldn't open the desktop/i)).toBeTruthy();
    expect(FakeWebSocket.instances).toHaveLength(3);
    fireEvent.click(screen.getByRole("button", { name: /reconnect/i }));
    expect(FakeWebSocket.instances).toHaveLength(4);
  });
});
