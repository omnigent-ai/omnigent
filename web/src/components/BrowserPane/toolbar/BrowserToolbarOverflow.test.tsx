import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { BrowserToolbarOverflow, MIN_ADDRESS_WIDTH } from "./BrowserToolbarOverflow";

// jsdom lays nothing out: each element gets the width a test gives it.
const widths = new Map<Element, number>();
const sized = (el: Element, width: number) => widths.set(el, width);
let resized: (() => void)[] = [];

beforeEach(() => {
  vi.spyOn(Element.prototype, "getBoundingClientRect").mockImplementation(function (this: Element) {
    const width = widths.get(this) ?? 0;
    return { x: 0, y: 0, left: 0, top: 0, right: width, bottom: 24, width, height: 24 } as DOMRect;
  });
  (globalThis as unknown as { ResizeObserver: unknown }).ResizeObserver = class {
    constructor(callback: () => void) {
      resized.push(callback);
    }
    observe() {}
    unobserve() {}
    disconnect() {}
  };
});

afterEach(() => {
  cleanup();
  widths.clear();
  resized = [];
  vi.restoreAllMocks();
  vi.clearAllMocks();
});

const devTools = vi.fn();
const cookies = vi.fn();
const annotate = vi.fn();

function Toolbar({
  tools = true,
  extra = false,
  legacy = false,
  active = true,
}: {
  /** The design tools group (its error boundary can drop it). */
  tools?: boolean;
  /** One more tool, inside the group. */
  extra?: boolean;
  /** The old design mode button, shown (when the tools' chunk fails). */
  legacy?: boolean;
  /** Whether the pane is the one showing. */
  active?: boolean;
} = {}) {
  return (
    <div data-testid="row">
      <button type="button" aria-label="Reload">
        r
      </button>
      <input aria-label="Address bar" />
      <button type="button" aria-label="Toggle DevTools" onClick={devTools}>
        <svg data-testid="wrench" />
      </button>
      <button type="button" aria-label="Import cookies from Chrome" onClick={cookies} disabled>
        c
      </button>
      {tools && (
        <div role="group" aria-label="Design tools">
          <button type="button" aria-label="Annotate an element" aria-pressed onClick={annotate}>
            a
          </button>
          <button type="button" aria-label="Draw on the page" aria-pressed={false}>
            t
          </button>
          {extra && (
            <button type="button" aria-label="Another tool">
              s
            </button>
          )}
        </div>
      )}
      <button type="button" aria-label="Old design mode" hidden={!legacy}>
        d
      </button>
      <BrowserToolbarOverflow active={active} />
    </div>
  );
}

const byLabel = (label: string) => screen.getByLabelText(label);
const more = () => screen.queryByRole("button", { name: "More tools" });

/** Lay the row out with the address bar `address` wide, and let the overflow measure it. */
async function layOut(address: number) {
  sized(screen.getByTestId("row"), 600);
  sized(byLabel("Address bar"), address);
  sized(byLabel("Toggle DevTools"), 24);
  sized(byLabel("Import cookies from Chrome"), 24);
  const group = screen.queryByRole("group", { name: "Design tools", hidden: true });
  if (group) sized(group, 60);
  await act(async () => {
    // The row's (the menu's positioning has its own, which wants entries).
    resized[0]?.();
  });
}

describe("BrowserToolbarOverflow", () => {
  it("waits for the row to be laid out before measuring it", async () => {
    render(<Toolbar />);
    // Nothing has a size yet (a hidden pane): that's not a narrow row.
    await act(async () => {
      for (const callback of resized) callback();
    });
    expect(more()).toBeNull();
    expect(byLabel("Toggle DevTools")).not.toHaveAttribute("inert");
  });

  it("leaves the tools in the row while the address bar has room", async () => {
    render(<Toolbar />);
    await layOut(MIN_ADDRESS_WIDTH + 50);
    expect(more()).toBeNull();
    expect(byLabel("Toggle DevTools")).not.toHaveAttribute("inert");
  });

  it("moves the tools into a More tools menu when the address bar would be too narrow", async () => {
    render(<Toolbar />);
    await layOut(MIN_ADDRESS_WIDTH - 40);
    expect(more()).toBeInTheDocument();
    // Out of the row, but still laid out (the design tools' Escape needs them on screen).
    for (const label of ["Toggle DevTools", "Import cookies from Chrome"]) {
      expect(byLabel(label)).toHaveAttribute("inert");
    }
    expect(screen.getByRole("group", { name: "Design tools", hidden: true })).toHaveAttribute(
      "inert",
    );
    expect(byLabel("Reload")).not.toHaveAttribute("inert");
    expect(byLabel("Address bar")).not.toHaveAttribute("inert");

    await act(async () => {
      fireEvent.pointerDown(more()!, { button: 0, pointerType: "mouse" });
    });
    const menu = screen.getByRole("menu");
    const items = [...menu.querySelectorAll('[role^="menuitem"]')].map((item) => item.textContent);
    // The hidden design-mode button isn't offered.
    expect(items).toEqual([
      "Toggle DevTools",
      "Import cookies from Chrome",
      "Annotate an element",
      "Draw on the page",
    ]);
    expect(within(menu).getByRole("separator")).toBeInTheDocument();
    expect(
      within(menu).getByRole("menuitem", { name: "Import cookies from Chrome" }),
    ).toHaveAttribute("data-disabled");
    expect(
      within(menu).getByRole("menuitemcheckbox", { name: "Annotate an element" }),
    ).toHaveAttribute("aria-checked", "true");
    expect(
      within(menu).getByRole("menuitemcheckbox", { name: "Draw on the page" }),
    ).toHaveAttribute("aria-checked", "false");
    // The row's own icon, beside the name.
    expect(within(menu).getByTestId("wrench")).toBeInTheDocument();
  });

  describe("in the desktop app", () => {
    const STILL = {
      ok: true,
      png: "data:image/png;base64,AAAA",
      rect: { x: 320, y: 72, width: 480, height: 400 },
      aspect: 0.75,
    };
    const still = () =>
      document.querySelector<HTMLImageElement>("[data-testid='browser-page-still']");
    const desktop = (freeze: unknown) => {
      const calls: string[] = [];
      const bridge = {
        browserDesignTools: vi.fn(async (args: Record<string, unknown>) => {
          calls.push(String(args.op));
          return typeof freeze === "function" ? (freeze as () => unknown)() : freeze;
        }),
        browserSetSuppressed: vi.fn(async (hidden: boolean) => {
          // The still is in the page's place before the page is hidden.
          calls.push(`hide:${hidden}:${still() ? "still" : "blank"}`);
          return { ok: true };
        }),
        calls,
      };
      (window as unknown as { omnigentDesktop?: unknown }).omnigentDesktop = bridge;
      return bridge;
    };
    afterEach(() => {
      (window as unknown as { omnigentDesktop?: unknown }).omnigentDesktop = undefined;
    });
    const openMore = async () => {
      await act(async () => {
        fireEvent.pointerDown(more()!, { button: 0, pointerType: "mouse" });
      });
    };

    it("shows a still of the page in its place while the menu hides it, so it doesn't go blank", async () => {
      const bridge = desktop(STILL);
      render(
        <div data-browser-pane-conversation="conv_1">
          <Toolbar />
        </div>,
      );
      await layOut(MIN_ADDRESS_WIDTH - 40);
      await openMore();
      expect(bridge.browserDesignTools).toHaveBeenCalledWith({
        op: "freezeFrame",
        conversationId: "conv_1",
      });
      expect(screen.getByRole("menu")).toBeInTheDocument();
      expect(bridge.calls).toEqual(["freezeFrame", "hide:true:still"]);
      // Where the page is, at the page's own proportions, outside any transformed panel.
      expect(still()).toHaveAttribute("src", STILL.png);
      expect(still()?.parentElement).toBe(document.body);
      expect(still()).toHaveStyle({ left: "320px", top: "72px", width: "480px", height: "360px" });
      await act(async () => {
        fireEvent.keyDown(screen.getByRole("menu"), { key: "Escape" });
      });
      expect(bridge.calls.at(-1)).toBe("hide:false:still");
      // Gone once the page is back.
      await waitFor(() => expect(still()).toBeNull());
    });

    it("opens the menu without a still when the page's capture never answers", async () => {
      vi.useFakeTimers();
      try {
        desktop(
          () =>
            new Promise(() => {
              // never settles
            }),
        );
        render(
          <div data-browser-pane-conversation="conv_1">
            <Toolbar />
          </div>,
        );
        await layOut(MIN_ADDRESS_WIDTH - 40);
        await openMore();
        expect(screen.queryByRole("menu")).toBeNull();
        await act(async () => {
          await vi.advanceTimersByTimeAsync(2500);
        });
        expect(screen.getByRole("menu")).toBeInTheDocument();
        expect(still()).toBeNull();
      } finally {
        vi.useRealTimers();
      }
    });

    it("doesn't open late when a press elsewhere came while the page was being captured", async () => {
      let answer!: (value: unknown) => void;
      desktop(
        () =>
          new Promise((resolve) => {
            answer = resolve;
          }),
      );
      render(
        <div data-browser-pane-conversation="conv_1">
          <Toolbar />
        </div>,
      );
      await layOut(MIN_ADDRESS_WIDTH - 40);
      await openMore();
      await act(async () => {
        fireEvent.pointerDown(document.body);
      });
      await act(async () => {
        answer(STILL);
      });
      expect(screen.queryByRole("menu")).toBeNull();
      expect(still()).toBeNull();
    });

    it("doesn't open late when Escape came while the page was being captured", async () => {
      let answer!: (value: unknown) => void;
      const bridge = desktop(
        () =>
          new Promise((resolve) => {
            answer = resolve;
          }),
      );
      render(
        <div data-browser-pane-conversation="conv_1">
          <Toolbar />
        </div>,
      );
      await layOut(MIN_ADDRESS_WIDTH - 40);
      await openMore();
      await act(async () => {
        fireEvent.keyDown(document.body, { key: "Escape" });
      });
      await act(async () => {
        answer(STILL);
      });
      expect(screen.queryByRole("menu")).toBeNull();
      expect(still()).toBeNull();
      expect(bridge.browserSetSuppressed).not.toHaveBeenCalledWith(true);
    });

    it("doesn't open late when focus left the app for the native page while it was captured", async () => {
      let answer!: (value: unknown) => void;
      const bridge = desktop(
        () =>
          new Promise((resolve) => {
            answer = resolve;
          }),
      );
      render(
        <div data-browser-pane-conversation="conv_1">
          <Toolbar />
        </div>,
      );
      await layOut(MIN_ADDRESS_WIDTH - 40);
      await openMore();
      await act(async () => {
        window.dispatchEvent(new Event("blur"));
      });
      await act(async () => {
        answer(STILL);
      });
      expect(screen.queryByRole("menu")).toBeNull();
      expect(still()).toBeNull();
      expect(bridge.browserSetSuppressed).not.toHaveBeenCalledWith(true);
    });

    it("closes its menu, and drops its still, when its pane goes inactive", async () => {
      const bridge = desktop(STILL);
      const row = (active: boolean) => (
        <div data-browser-pane-conversation="conv_1">
          <Toolbar active={active} />
        </div>
      );
      const { rerender } = render(row(true));
      await layOut(MIN_ADDRESS_WIDTH - 40);
      await openMore();
      expect(screen.getByRole("menu")).toBeInTheDocument();
      expect(still()).not.toBeNull();
      await act(async () => {
        rerender(row(false));
      });
      expect(screen.queryByRole("menu")).toBeNull();
      expect(still()).toBeNull();
      expect(bridge.calls.at(-1)).toBe("hide:false:blank");
    });

    it("doesn't open from a capture that finished after the row widened", async () => {
      let release!: (value: unknown) => void;
      const pending = new Promise((resolve) => {
        release = resolve;
      });
      desktop(() => pending);
      render(
        <div data-browser-pane-conversation="conv_1">
          <Toolbar />
        </div>,
      );
      await layOut(MIN_ADDRESS_WIDTH - 40);
      await openMore();
      // Widened, so the tools are back in the row, while the page is still being captured.
      await layOut(MIN_ADDRESS_WIDTH + 130);
      expect(more()).toBeNull();
      await act(async () => {
        release(STILL);
      });
      await layOut(MIN_ADDRESS_WIDTH - 40);
      expect(more()).not.toBeNull();
      expect(screen.queryByRole("menu")).toBeNull();
      expect(still()).toBeNull();
    });

    it("leaves the tools in the row in an app that can't hide its page for the menu", async () => {
      (window as unknown as { omnigentDesktop?: unknown }).omnigentDesktop = {
        browserOpenOrNavigate: vi.fn(),
      };
      render(<Toolbar />);
      await layOut(MIN_ADDRESS_WIDTH - 40);
      expect(more()).toBeNull();
      expect(byLabel("Toggle DevTools").closest("[inert]")).toBeNull();
    });

    it("still opens the menu where there's no still (an older app)", async () => {
      const bridge = desktop({ ok: false, error: "unknown design tools operation" });
      render(
        <div data-browser-pane-conversation="conv_1">
          <Toolbar />
        </div>,
      );
      await layOut(MIN_ADDRESS_WIDTH - 40);
      await openMore();
      expect(screen.getByRole("menu")).toBeInTheDocument();
      expect(still()).toBeNull();
      expect(bridge.browserSetSuppressed).toHaveBeenLastCalledWith(true);
    });
  });

  it("runs the row's own button for the item chosen", async () => {
    render(<Toolbar />);
    await layOut(MIN_ADDRESS_WIDTH - 40);
    await act(async () => {
      fireEvent.pointerDown(more()!, { button: 0, pointerType: "mouse" });
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("menuitemcheckbox", { name: "Annotate an element" }));
    });
    expect(annotate).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("menu")).toBeNull();
    // Back out of reach once it ran.
    expect(byLabel("Annotate an element").closest("[inert]")).not.toBeNull();
  });

  it("puts the tools back in the row once there's room again", async () => {
    render(<Toolbar />);
    await layOut(MIN_ADDRESS_WIDTH - 40);
    const style = byLabel("Toggle DevTools").getAttribute("style");
    expect(style).toContain("position: absolute");
    // Collapsed, the address bar also has the tools' 108px: it needs that much more, and a
    // margin, before they come back.
    await layOut(MIN_ADDRESS_WIDTH + 100);
    expect(more()).not.toBeNull();
    await layOut(MIN_ADDRESS_WIDTH + 130);
    expect(more()).toBeNull();
    expect(byLabel("Toggle DevTools")).not.toHaveAttribute("inert");
    expect(byLabel("Toggle DevTools").getAttribute("style")).toBeFalsy();
  });

  it("closes its menu when the tools go back in the row, so it doesn't reopen by itself", async () => {
    render(<Toolbar />);
    await layOut(MIN_ADDRESS_WIDTH - 40);
    await act(async () => {
      fireEvent.pointerDown(more()!, { button: 0, pointerType: "mouse" });
    });
    expect(screen.getByRole("menu")).toBeInTheDocument();
    await layOut(MIN_ADDRESS_WIDTH + 130);
    expect(more()).toBeNull();
    await layOut(MIN_ADDRESS_WIDTH - 40);
    expect(more()).not.toBeNull();
    expect(screen.queryByRole("menu")).toBeNull();
  });

  it("collapses when a tool appears inside a group and squeezes the address bar", async () => {
    const { rerender } = render(<Toolbar />);
    await layOut(MIN_ADDRESS_WIDTH + 10);
    expect(more()).toBeNull();
    // A tool added to the group; no row child comes or goes.
    sized(byLabel("Address bar"), MIN_ADDRESS_WIDTH - 10);
    await act(async () => {
      rerender(<Toolbar extra />);
    });
    expect(more()).not.toBeNull();
  });

  it("moves the old design mode button too when it shows up late", async () => {
    const { rerender } = render(<Toolbar />);
    await layOut(MIN_ADDRESS_WIDTH - 40);
    expect(more()).not.toBeNull();
    await act(async () => {
      rerender(<Toolbar legacy />);
    });
    expect(byLabel("Old design mode").closest("[inert]")).not.toBeNull();
  });

  it("forgets a group that went away, in its menu and in what it would take back", async () => {
    const { rerender } = render(<Toolbar />);
    await layOut(MIN_ADDRESS_WIDTH - 40);
    await act(async () => {
      rerender(<Toolbar tools={false} />);
    });
    await act(async () => {
      fireEvent.pointerDown(more()!, { button: 0, pointerType: "mouse" });
    });
    expect(screen.queryByRole("menuitemcheckbox", { name: "Annotate an element" })).toBeNull();
    await act(async () => {
      fireEvent.keyDown(screen.getByRole("menu"), { key: "Escape" });
    });
    // DevTools and cookies took 48px: that, and the margin, is all it needs back.
    await layOut(MIN_ADDRESS_WIDTH + 70);
    expect(more()).toBeNull();
  });
});
