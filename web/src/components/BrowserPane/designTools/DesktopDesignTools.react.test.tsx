// Annotate on a React dev build, on the desktop Browser pane: the component names on the
// outline and the pick, and the step out to the parent component, asked of main.
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { createRef, type MutableRefObject } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type * as OutboxModule from "./core/designOutbox";

const queued = vi.hoisted(() => vi.fn((_request: unknown) => "request_1"));
vi.mock("./core/designOutbox", async (importOriginal) => ({
  ...(await importOriginal<typeof OutboxModule>()),
  queueDesignRequest: queued,
}));
import { DesktopDesignTools } from "./DesktopDesignTools";
import { resetDesignOutbox } from "./core/designOutbox";
import { resetDesignTools, tabTools } from "./core/designToolsStore";

const VIEW = "conv_1";
const PNG = "data:image/png;base64,iVBORw0KGgo=";
const HIT = {
  element: { tag: "button", text: "Track order" },
  rect: { x: 10, y: 10, width: 80, height: 24 },
  key: "e1",
};

type Bridge = (args: Call) => Promise<unknown>;

interface Call {
  op: string;
  session?: string;
  [key: string]: unknown;
}

// main's page operations (designTools.js), which the fake page answers.
const PAGE_OPS = new Set(["hitTest", "react", "reactParent", "elementRect"]);

/** A desktop shell's design tools bridge, whose page answers main's ops with `page`. */
function fakeShell() {
  const calls: Call[] = [];
  let openings = 0;
  const page = vi.fn(async (_call: Call): Promise<string> => "null");
  const bridge = {
    browserDesignTools: vi.fn(async (args: Call) => {
      calls.push(args);
      if (args.op === "start") {
        openings += 1;
        return { ok: true, session: `open_${openings}`, frame: `frame_${openings}` };
      }
      if (args.op === "capture") {
        return { ok: true, png: PNG, width: 8, height: 8, viewport: { width: 800, height: 600 } };
      }
      if (PAGE_OPS.has(args.op)) return { ok: true, result: await page(args) };
      return { ok: true };
    }),
    onBrowserDesignToolsEvent: () => () => {},
  };
  (window as unknown as { omnigentDesktop?: unknown }).omnigentDesktop = bridge;
  return { page, ops: (op: string) => calls.filter((call) => call.op === op) };
}

/** `window.open` as main lets it through: an overlay document (here, a frame's). */
function fakeOverlays() {
  const opened: Window[] = [];
  vi.spyOn(window, "open").mockImplementation(() => {
    const frame = document.createElement("iframe");
    document.body.append(frame);
    const win = frame.contentWindow!;
    Object.defineProperty(win, "close", { value: vi.fn() });
    opened.push(win);
    return win;
  });
  return { view: () => within(opened.at(-1)!.document.body) };
}

function renderTools() {
  const container = createRef<HTMLDivElement>() as MutableRefObject<HTMLDivElement | null>;
  const box = (element: HTMLDivElement | null) => {
    container.current = element;
    if (element) element.getBoundingClientRect = () => ({ width: 800, height: 600 }) as DOMRect;
  };
  render(
    <>
      <div ref={box} />
      <DesktopDesignTools viewId={VIEW} hasView url="https://example.com/" container={container} />
    </>,
  );
}

const settle = () =>
  act(async () => {
    for (let turn = 0; turn < 5; turn += 1) {
      // oxlint-disable-next-line no-await-in-loop -- let queued work run, turn by turn
      await new Promise((resolve) => {
        setTimeout(resolve, 0);
      });
    }
  });

async function openAnnotate() {
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: "Annotate an element" }));
  });
  await settle();
}

beforeEach(() => {
  resetDesignTools();
  resetDesignOutbox();
  queued.mockClear();
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  for (const frame of document.querySelectorAll("iframe")) frame.remove();
  delete (window as unknown as { omnigentDesktop?: unknown }).omnigentDesktop;
});

describe("DesktopDesignTools: Annotate on a React page", () => {
  it("names the pick's React component, and steps out to the parent component", async () => {
    const shell = fakeShell();
    const overlays = fakeOverlays();
    const cart = {
      element: { tag: "section", testId: "cart" },
      rect: { x: 4, y: 4, width: 200, height: 120 },
      key: "e2",
    };
    shell.page.mockImplementation(async (call) => {
      if (call.op === "hitTest") return JSON.stringify(HIT);
      if (call.op === "react") {
        return JSON.stringify({ components: ["TrackButton", "Cart"], enclosing: true });
      }
      if (call.op === "reactParent") {
        return JSON.stringify({ ...cart, react: { components: ["Cart"] } });
      }
      if (call.op === "elementRect") return JSON.stringify({ x: 6, y: 8, width: 200, height: 120 });
      return "null";
    });
    renderTools();
    await openAnnotate();
    fireEvent.click(overlays.view().getByTestId("annotate-layer"), { clientX: 20, clientY: 30 });
    await settle();
    expect(shell.ops("react")).toEqual([
      expect.objectContaining({ session: "open_1", target: { key: "e1" } }),
    ]);
    expect(overlays.view().getByText('TrackButton · button "Track order"')).toBeInTheDocument();
    await act(async () => {
      fireEvent.click(overlays.view().getByRole("button", { name: "Parent component" }));
    });
    await settle();
    expect(shell.ops("reactParent")).toEqual([expect.objectContaining({ key: "e1" })]);
    expect(overlays.view().getByText(/^Cart · section/)).toBeInTheDocument();
    // Nothing further out: no more stepping.
    expect(overlays.view().queryByRole("button", { name: "Parent component" })).toBeNull();
    const field = overlays.view().getByLabelText("What should change?");
    fireEvent.change(field, { target: { value: "More padding" } });
    await act(async () => {
      fireEvent.keyDown(field, { key: "Enter" });
    });
    await settle();
    // Found again by its key for the screenshot, not by the click (that's the button).
    expect(shell.ops("elementRect")).toEqual([expect.objectContaining({ key: "e2" })]);
    expect(shell.ops("hitTest")).toHaveLength(1);
    expect(shell.ops("capture")).toHaveLength(1);
    expect(queued).toHaveBeenCalledWith(
      expect.objectContaining({ text: expect.stringContaining('React component: "Cart"') }),
    );
  });

  it("names the hovered element's React component before it's picked, and keeps it on the pick", async () => {
    const shell = fakeShell();
    const overlays = fakeOverlays();
    let full: (answer: string) => void = () => {};
    shell.page.mockImplementation(async (call) => {
      if (call.op === "hitTest") return JSON.stringify(HIT);
      if (call.op === "react" && call.brief === true) {
        return JSON.stringify({ components: ["TrackButton"], enclosing: true });
      }
      // The pick's full lookup (sources too) takes its time.
      if (call.op === "react") {
        return new Promise<string>((resolve) => {
          full = resolve;
        });
      }
      return "null";
    });
    renderTools();
    await openAnnotate();
    const layer = overlays.view().getByTestId("annotate-layer");
    await act(async () => {
      fireEvent.pointerMove(layer, { clientX: 20, clientY: 30 });
    });
    await settle();
    expect(overlays.view().getByText('TrackButton · button "Track order"')).toBeInTheDocument();
    // Moving over the same element asks again only for the hit, not for React.
    await act(async () => {
      fireEvent.pointerMove(layer, { clientX: 22, clientY: 31 });
    });
    await settle();
    expect(shell.ops("react")).toEqual([
      expect.objectContaining({ session: "open_1", target: { key: "e1" }, brief: true }),
    ]);
    fireEvent.click(layer, { clientX: 20, clientY: 30 });
    await settle();
    // Picked with what hovering found, while the full lookup is still out.
    expect(overlays.view().getByText('TrackButton · button "Track order"')).toBeInTheDocument();
    expect(overlays.view().getByRole("button", { name: "Parent component" })).toBeInTheDocument();
    expect(shell.ops("react").at(-1)).toEqual(
      expect.not.objectContaining({ brief: expect.anything() }),
    );
    await act(async () => {
      full(JSON.stringify({ components: ["TrackButton", "Cart"], enclosing: true }));
    });
    await settle();
    expect(tabTools(VIEW).picked?.react?.components).toEqual(["TrackButton", "Cart"]);
  });

  it("names the element hovered last, skipping the ones crossed while React was asked", async () => {
    const shell = fakeShell();
    const overlays = fakeOverlays();
    const element = (key: string, text: string) => ({
      element: { tag: "button", text },
      rect: { x: 10, y: 10, width: 80, height: 24 },
      key,
    });
    const hits = [element("e1", "One"), element("e2", "Two"), element("e3", "Three")];
    const answers: { key: string; resolve: (answer: string) => void }[] = [];
    shell.page.mockImplementation(async (call) => {
      if (call.op === "hitTest") return JSON.stringify(hits[Number(call.x) - 1]);
      if (call.op === "react") {
        const { key } = call.target as { key: string };
        return new Promise<string>((resolve) => {
          answers.push({ key, resolve });
        });
      }
      return "null";
    });
    renderTools();
    await openAnnotate();
    const layer = overlays.view().getByTestId("annotate-layer");
    for (const x of [1, 2, 3]) {
      // oxlint-disable-next-line no-await-in-loop -- one hover at a time
      await act(async () => {
        fireEvent.pointerMove(layer, { clientX: x, clientY: 1 });
      });
      // oxlint-disable-next-line no-await-in-loop -- one hover at a time
      await settle();
    }
    // One lookup at a time: e1's is out; e2 was crossed meanwhile, e3 is under the pointer.
    expect(answers.map(({ key }) => key)).toEqual(["e1"]);
    await act(async () => {
      answers[0]!.resolve(JSON.stringify({ components: ["First"] }));
    });
    await settle();
    // e1's name isn't put on e3.
    expect(overlays.view().getByText('button "Three"')).toBeInTheDocument();
    expect(answers.map(({ key }) => key)).toEqual(["e1", "e3"]);
    await act(async () => {
      answers[1]!.resolve(JSON.stringify({ components: ["Third"] }));
    });
    await settle();
    expect(overlays.view().getByText('Third · button "Three"')).toBeInTheDocument();
  });

  it("sends the DOM details alone where main says nothing about React (an older app)", async () => {
    const shell = fakeShell();
    const overlays = fakeOverlays();
    shell.page.mockImplementation(async () => JSON.stringify(HIT));
    // An older main refuses the React operations, as it does any request it doesn't know.
    const shellBridge = (window as unknown as { omnigentDesktop: { browserDesignTools: Bridge } })
      .omnigentDesktop;
    const known = shellBridge.browserDesignTools;
    shellBridge.browserDesignTools = vi.fn(async (args: Call) =>
      ["react", "reactParent", "elementRect"].includes(args.op)
        ? { ok: false, error: "unknown design tools request" }
        : known(args),
    );
    renderTools();
    await openAnnotate();
    fireEvent.click(overlays.view().getByTestId("annotate-layer"), { clientX: 20, clientY: 30 });
    await settle();
    expect(overlays.view().getByText('button "Track order"')).toBeInTheDocument();
    expect(overlays.view().queryByRole("button", { name: "Parent component" })).toBeNull();
    expect(tabTools(VIEW).picked?.react).toBeUndefined();
    const field = overlays.view().getByLabelText("What should change?");
    fireEvent.change(field, { target: { value: "More padding" } });
    await act(async () => {
      fireEvent.keyDown(field, { key: "Enter" });
    });
    await settle();
    // The request goes out with the element's DOM details and no React lines.
    expect(queued).toHaveBeenCalledWith(
      expect.objectContaining({ text: expect.stringContaining("Track order") }),
    );
    expect(JSON.stringify(queued.mock.calls.at(-1))).not.toContain("React");
  });
});
