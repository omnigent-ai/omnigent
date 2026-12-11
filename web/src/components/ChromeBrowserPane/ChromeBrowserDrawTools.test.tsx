// Guards Draw in the Chrome browser tab: drawing on a still of the frame, sending it through the
// real compositor and outbox, keeping marks on the still, Esc ownership, and when Draw closes.
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useRef } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DecodedImage, fakeImageDecoding, pixelAt, pngSize } from "@/test/decodedImages";
import {
  resetDesignOutbox,
  useDesignOutbox,
} from "@/components/BrowserPane/designTools/core/designOutbox";
import {
  resetDesignTools,
  tabTools,
} from "@/components/BrowserPane/designTools/core/designToolsStore";
import { browserViewOwnerId } from "@/lib/browserTabs";
import { isEscapeOwnerOpen } from "@/lib/hotkeys";
import { ChromeBrowserDrawTools, PAGE_AWAY_GRACE_MS } from "./ChromeBrowserDrawTools";
import { chromeBrowserDesignTabId } from "./chromeBrowserDrawing";

const TAB = chromeBrowserDesignTabId("conv_1");
const PAGE_URL = "https://example.com/orders?id=7";
let stageBox = { left: 10, top: 20, width: 640, height: 400 };
const FRAME_SIZE = { width: 1280, height: 800 };

function Pane({
  usable = true,
  active = true,
  url = PAGE_URL,
  page = `t1 ${url}`,
  frameSize = FRAME_SIZE,
}: {
  usable?: boolean;
  active?: boolean;
  url?: string;
  page?: string;
  /** The frame canvas's pixels; 0x0 until a frame is painted. */
  frameSize?: { width: number; height: number };
}) {
  const frame = useRef<HTMLCanvasElement | null>(null);
  const stage = useRef<HTMLDivElement | null>(null);
  return (
    <>
      <ChromeBrowserDrawTools
        tabId={TAB}
        url={url}
        page={page}
        frame={frame}
        stage={stage}
        usable={usable}
        active={active}
      />
      <div ref={stage} data-testid="stage">
        <canvas ref={frame} {...frameSize} data-testid="frame" />
      </div>
    </>
  );
}

async function openDraw() {
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: "Draw on the page" }));
  });
}

// The stage's ResizeObservers, called as a pane resize would.
const observers = new Set<ResizeObserverCallback>();
class StageResizeObserver {
  private readonly callback: ResizeObserverCallback;
  constructor(callback: ResizeObserverCallback) {
    this.callback = callback;
  }
  observe() {
    observers.add(this.callback);
  }
  unobserve() {}
  disconnect() {
    observers.delete(this.callback);
  }
}

/** Resize the stage to `box`, telling its observers. */
function resizeStage(box: typeof stageBox) {
  stageBox = box;
  act(() => {
    for (const callback of [...observers]) callback([], {} as ResizeObserver);
  });
}

/** A pen stroke from `from` to `to`, in the window's coordinates. */
async function stroke(from: [number, number], to: [number, number]) {
  fireEvent.pointerDown(screen.getByTestId("draw-layer"), { clientX: from[0], clientY: from[1] });
  await act(async () => {
    fireEvent.pointerUp(window, { clientX: to[0], clientY: to[1] });
  });
}

beforeEach(() => {
  resetDesignTools();
  resetDesignOutbox();
  stageBox = { left: 10, top: 20, width: 640, height: 400 };
  observers.clear();
  vi.stubGlobal("ResizeObserver", StageResizeObserver);
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (
    this: HTMLElement,
  ) {
    return (
      this.dataset.testid === "stage" ? stageBox : { left: 0, top: 0, width: 0, height: 0 }
    ) as DOMRect;
  });
});

afterEach(() => {
  vi.useRealTimers();
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  resetDesignOutbox();
});

/** The one request Draw hands the outbox, once the real capture has encoded its screenshot. */
async function sentRequest() {
  await waitFor(() => expect(useDesignOutbox.getState().requests).toHaveLength(1));
  return useDesignOutbox.getState().requests[0]!;
}

describe("ChromeBrowserDrawTools", () => {
  it("draws on a still of the frame and sends it at the frame's resolution", async () => {
    const capture = fakeImageDecoding();
    render(<Pane />);
    const paint = (color: string) => {
      const live = screen.getByTestId("frame") as HTMLCanvasElement;
      const context = live.getContext("2d");
      if (!context) throw new Error("no 2D context");
      context.fillStyle = color;
      context.fillRect(0, 0, live.width, live.height);
    };
    paint("#00ff00");
    await openDraw();
    // New frames keep painting the live canvas underneath; the still is what's sent.
    paint("#0000ff");
    expect(tabTools(TAB).tool).toBe("draw");
    // The still sits where the frame is shown: 1280x800 fit in the 640x400 stage.
    expect(screen.getByTestId("frame-still")).toHaveStyle({
      left: "10px",
      top: "20px",
      width: "640px",
      height: "400px",
    });

    await stroke([20, 30], [70, 60]);
    expect(tabTools(TAB).shapes).toEqual([
      expect.objectContaining({
        kind: "pen",
        points: [
          { x: 10, y: 10 },
          { x: 60, y: 40 },
        ],
      }),
    ]);
    fireEvent.change(screen.getByRole("textbox", { name: "Note for the agent" }), {
      target: { value: "Make this bigger" },
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Send to agent" }));
    });

    const request = await sentRequest();
    expect(request).toMatchObject({
      tabId: TAB,
      conversationId: "conv_1",
      tool: "draw",
      label: "Draw: Make this bigger",
      text: expect.stringContaining("Page: https://example.com\n"),
    });
    // The frame's own 1280x800, the marks scaled up from the 640x400 they were drawn at.
    expect(request.files).toHaveLength(1);
    expect(await pngSize(request.files[0]!)).toEqual({ width: 1280, height: 800 });
    // The pen line from (10, 10) to (60, 40) on the half-size still crosses (70, 50) in it.
    const [shot] = capture.encoded;
    if (!shot) throw new Error("nothing was encoded");
    expect(pixelAt(shot, 70, 50)).toEqual([229, 72, 77, 255]);
    expect(pixelAt(shot, 1000, 700)).toEqual([0, 255, 0, 255]);
    expect(browserViewOwnerId(TAB)).toBe("conv_1");
    expect(tabTools(TAB).tool).toBeNull();
    expect(screen.getByRole("status")).toHaveTextContent("Sending to agent…");
  });

  it("keeps marks on the still, at their on-screen line width, and the note, when the pane is resized", async () => {
    const capture = fakeImageDecoding();
    render(<Pane />);
    await openDraw();
    // A level pen line across the 640-wide still, a note being typed, then the pane resized
    // to half as wide.
    await stroke([20, 120], [200, 120]);
    const note = screen.getByRole("textbox", { name: "Note for the agent" });
    note.focus();
    fireEvent.change(note, { target: { value: "Tighten" } });
    resizeStage({ left: 10, top: 20, width: 320, height: 400 });

    // The note keeps its focus and words.
    expect(screen.getByRole("textbox", { name: "Note for the agent" })).toBe(note);
    expect(document.activeElement).toBe(note);
    expect(note).toHaveValue("Tighten");

    // The still is 320x200, centered down the stage, and the line moved with it.
    expect(screen.getByTestId("frame-still")).toHaveStyle({ top: "120px", width: "320px" });
    expect(tabTools(TAB).shapes[0]?.points).toEqual([
      { x: 5, y: 50 },
      { x: 95, y: 50 },
    ]);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Send to agent" }));
    });
    await sentRequest();

    // The 1280-wide frame is shown at a quarter, so the 3px line is 12 of its pixels thick,
    // not the 6 it would be had it shrunk with the still.
    const [shot] = capture.encoded;
    if (!shot) throw new Error("nothing was encoded");
    const column = Array.from({ length: 40 }, (_, row) => pixelAt(shot, 200, 180 + row));
    const solid = column.filter(
      ([red, green, blue, alpha]) => [red, green, blue, alpha].join() === "229,72,77,255",
    ).length;
    expect(solid).toBeGreaterThanOrEqual(10);
    expect(solid).toBeLessThanOrEqual(12);
  });

  it.each([
    {
      how: "resizes, and moves it with the still",
      stage: { left: 10, top: 20, width: 320, height: 400 },
      still: { top: "120px", width: "320px" },
      points: [
        { x: 5, y: 5 },
        { x: 30, y: 20 },
      ],
    },
    {
      // Only taller: the 640-wide still keeps its width and moves down to stay centered.
      how: "moves the still without resizing it",
      stage: { left: 10, top: 20, width: 640, height: 600 },
      still: { top: "120px", width: "640px" },
      points: [
        { x: 10, y: 10 },
        { x: 60, y: 40 },
      ],
    },
  ])(
    "ends a stroke being drawn where it is when the pane $how",
    async ({ stage, still, points }) => {
      render(<Pane />);
      await openDraw();
      const layer = screen.getByTestId("draw-layer");
      fireEvent.pointerDown(layer, { clientX: 20, clientY: 30 });
      fireEvent.pointerMove(layer, { clientX: 70, clientY: 60 });

      resizeStage(stage);
      expect(screen.getByTestId("frame-still")).toHaveStyle(still);
      // Moving and letting go afterwards add nothing more.
      fireEvent.pointerMove(layer, { clientX: 80, clientY: 160 });
      await act(async () => {
        fireEvent.pointerUp(window, { clientX: 80, clientY: 160 });
      });

      expect(tabTools(TAB).shapes).toEqual([expect.objectContaining({ kind: "pen", points })]);
    },
  );

  it("rescales marks once a send that held them fails", async () => {
    fakeImageDecoding();
    // The screenshot waits on its image, then fails.
    let failDecode: (error: Error) => void = () => {};
    vi.spyOn(DecodedImage.prototype, "decode").mockImplementation(
      () =>
        new Promise((_resolve, reject) => {
          failDecode = reject;
        }),
    );
    render(<Pane />);
    await openDraw();
    await stroke([20, 30], [70, 60]);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Send to agent" }));
    });
    expect(screen.getByRole("button", { name: "Capturing…" })).toBeInTheDocument();

    // Resized while the send holds the marks; then it fails and they're editable again.
    resizeStage({ left: 10, top: 20, width: 320, height: 400 });
    await act(async () => {
      failDecode(new Error("The screenshot couldn't be drawn."));
    });

    expect(screen.getByRole("status")).toHaveTextContent("couldn't be drawn");
    expect(tabTools(TAB).shapes[0]?.points).toEqual([
      { x: 5, y: 5 },
      { x: 30, y: 20 },
    ]);
    // And sending again works, from the marks where they are now.
    vi.mocked(DecodedImage.prototype.decode).mockRestore();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Send to agent" }));
    });
    expect((await sentRequest()).files).toHaveLength(1);
  });

  it("moves words still being typed with the still when the pane is resized", async () => {
    render(<Pane />);
    await openDraw();
    fireEvent.click(screen.getByRole("button", { name: "Text" }));
    fireEvent.pointerDown(screen.getByTestId("draw-layer"), { clientX: 110, clientY: 120 });
    fireEvent.change(screen.getByRole("textbox", { name: "Text to add" }), {
      target: { value: "here" },
    });
    expect(tabTools(TAB).shapes).toEqual([]);

    resizeStage({ left: 10, top: 20, width: 320, height: 400 });

    // Put on the still where it was typed, (100, 100), then halved with everything else.
    expect(tabTools(TAB).shapes).toEqual([
      expect.objectContaining({ kind: "text", text: "here", points: [{ x: 50, y: 50 }] }),
    ]);
    // Focus stays in Draw, so Esc still closes it.
    expect(isEscapeOwnerOpen()).toBe(true);
    await act(async () => {
      fireEvent.keyDown(document.activeElement ?? document.body, { key: "Escape" });
    });
    expect(tabTools(TAB).tool).toBeNull();
  });

  it("takes Esc only while focus is in Draw, leaving it to the app elsewhere", async () => {
    render(
      <>
        <Pane />
        <textarea aria-label="Chat" />
      </>,
    );
    await openDraw();
    // Focus elsewhere: Esc is the app's (an approval prompt's, say), and Draw stays open.
    screen.getByRole("textbox", { name: "Chat" }).focus();
    expect(isEscapeOwnerOpen()).toBe(false);
    fireEvent.keyDown(screen.getByRole("textbox", { name: "Chat" }), { key: "Escape" });
    expect(tabTools(TAB).tool).toBe("draw");

    // A press on the still keeps focus in Draw, which then owns Esc and closes on it.
    fireEvent.pointerDown(screen.getByTestId("draw-layer"), { clientX: 20, clientY: 30 });
    expect(isEscapeOwnerOpen()).toBe(true);
    await act(async () => {
      fireEvent.keyDown(document.activeElement ?? document.body, { key: "Escape" });
    });
    expect(tabTools(TAB).tool).toBeNull();
    expect(screen.queryByTestId("draw-layer")).toBeNull();
    expect(isEscapeOwnerOpen()).toBe(false);
  });

  it("gives Esc back to the app on a press outside Draw after words are put down", async () => {
    render(
      <>
        <Pane />
        <div data-testid="elsewhere" />
      </>,
    );
    await openDraw();
    fireEvent.click(screen.getByRole("button", { name: "Text" }));
    fireEvent.pointerDown(screen.getByTestId("draw-layer"), { clientX: 110, clientY: 120 });
    const field = screen.getByRole("textbox", { name: "Text to add" });
    fireEvent.change(field, { target: { value: "here" } });
    // Enter puts the words down; their field goes, and Draw still owns Esc.
    fireEvent.keyDown(field, { key: "Enter" });
    expect(screen.queryByRole("textbox", { name: "Text to add" })).toBeNull();
    expect(isEscapeOwnerOpen()).toBe(true);

    // A press somewhere that takes no focus.
    fireEvent.pointerDown(screen.getByTestId("elsewhere"));
    expect(isEscapeOwnerOpen()).toBe(false);
    fireEvent.keyDown(document.body, { key: "Escape" });
    expect(tabTools(TAB).tool).toBe("draw");
  });

  it("owns Esc again on a press on the still after a press elsewhere that kept focus", async () => {
    render(
      <>
        <Pane />
        {/* An app control that keeps focus where it is when pressed. */}
        <button type="button" onMouseDown={(event) => event.preventDefault()}>
          Taller
        </button>
      </>,
    );
    await openDraw();
    const layer = screen.getByTestId("draw-layer");
    fireEvent.pointerDown(layer, { clientX: 20, clientY: 30 });
    fireEvent.pointerUp(window, { clientX: 20, clientY: 30 });
    const root = document.activeElement;
    expect(isEscapeOwnerOpen()).toBe(true);

    // Pressed elsewhere: Esc goes back to the app, though focus stayed in Draw.
    fireEvent.pointerDown(screen.getByRole("button", { name: "Taller" }));
    fireEvent.mouseDown(screen.getByRole("button", { name: "Taller" }));
    expect(document.activeElement).toBe(root);
    expect(isEscapeOwnerOpen()).toBe(false);

    // Pressing the still again takes it back, and Esc closes Draw.
    fireEvent.pointerDown(layer, { clientX: 20, clientY: 30 });
    fireEvent.pointerUp(window, { clientX: 20, clientY: 30 });
    expect(isEscapeOwnerOpen()).toBe(true);
    await act(async () => {
      fireEvent.keyDown(document.activeElement ?? document.body, { key: "Escape" });
    });
    expect(tabTools(TAB).tool).toBeNull();
  });

  it("leaves Draw open on an Esc an input method or the text being placed takes", async () => {
    render(<Pane />);
    await openDraw();
    fireEvent.click(screen.getByRole("button", { name: "Text" }));
    fireEvent.pointerDown(screen.getByTestId("draw-layer"), { clientX: 110, clientY: 120 });
    const field = screen.getByRole("textbox", { name: "Text to add" });

    // Composing: the input method's Escape cancels its candidate.
    fireEvent.keyDown(field, { key: "Escape", isComposing: true });
    expect(screen.getByRole("textbox", { name: "Text to add" })).toBe(field);
    // Then Esc cancels the words being placed, and only the next one closes Draw.
    fireEvent.keyDown(field, { key: "Escape" });
    expect(screen.queryByRole("textbox", { name: "Text to add" })).toBeNull();
    expect(tabTools(TAB).tool).toBe("draw");
    await act(async () => {
      fireEvent.keyDown(document.activeElement ?? document.body, { key: "Escape" });
    });
    expect(tabTools(TAB).tool).toBeNull();
  });

  it.each([
    ["the page navigates", { url: "https://example.org/later" }],
    ["another tab is shown", { page: `t2 ${PAGE_URL}` }],
  ])("closes, saying so, when %s under the still", async (_how, shown) => {
    const { rerender } = render(<Pane />);
    await openDraw();
    rerender(<Pane {...shown} />);

    expect(tabTools(TAB).tool).toBeNull();
    expect(screen.getByRole("status")).toHaveTextContent("The page changed, so the tool closed.");
  });

  it("closes at once when the pane is hidden, and shows no notice while it is", async () => {
    fakeImageDecoding();
    const { rerender } = render(<Pane />);
    await openDraw();
    await stroke([20, 30], [70, 60]);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Send to agent" }));
    });
    const request = await sentRequest();
    expect(screen.getByRole("status")).toHaveTextContent("Sending to agent…");
    await openDraw();
    expect(tabTools(TAB).tool).toBe("draw");

    rerender(<Pane active={false} />);
    await waitFor(() => expect(tabTools(TAB).tool).toBeNull());
    expect(screen.queryByRole("status")).toBeNull();
    // The request's later outcome doesn't bring a notice back over the app either.
    act(() => {
      useDesignOutbox.setState(({ requests }) => ({
        requests: requests.map((item) =>
          item.id === request.id ? { ...item, status: "sent" as const } : item,
        ),
      }));
    });
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("closes when the page goes away, unless it's back within a quick reconnect", async () => {
    vi.useFakeTimers();
    const { rerender } = render(<Pane />);
    await openDraw();
    rerender(<Pane usable={false} />);
    act(() => vi.advanceTimersByTime(PAGE_AWAY_GRACE_MS - 100));
    rerender(<Pane />);
    act(() => vi.advanceTimersByTime(PAGE_AWAY_GRACE_MS));
    expect(tabTools(TAB).tool).toBe("draw");

    rerender(<Pane usable={false} />);
    act(() => vi.advanceTimersByTime(PAGE_AWAY_GRACE_MS));
    expect(tabTools(TAB).tool).toBeNull();
  });

  it("can't open until a frame is on screen", async () => {
    // The pane says no page is shown: the button is off.
    const { rerender } = render(<Pane usable={false} frameSize={{ width: 0, height: 0 }} />);
    expect(screen.getByRole("button", { name: "Draw on the page" })).toBeDisabled();

    // The pane says it's shown, but no frame has been painted yet: nothing to draw on.
    rerender(<Pane frameSize={{ width: 0, height: 0 }} />);
    await openDraw();
    expect(tabTools(TAB).tool).toBeNull();
    expect(screen.queryByTestId("draw-layer")).toBeNull();
    expect(screen.getByRole("status")).toHaveTextContent("once the page is on screen");

    // Once one is painted, it opens on it.
    rerender(<Pane />);
    await openDraw();
    expect(tabTools(TAB).tool).toBe("draw");
    expect(screen.getByTestId("frame-still")).toBeInTheDocument();
  });
});
