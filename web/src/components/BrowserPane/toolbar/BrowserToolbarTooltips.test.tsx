import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { BrowserToolbarTooltips, OPEN_DELAY_MS } from "./BrowserToolbarTooltips";

function box(el: HTMLElement, left: number) {
  el.getBoundingClientRect = () =>
    ({ left, top: 10, right: left + 24, bottom: 34, width: 24, height: 24 }) as DOMRect;
}

function Toolbar() {
  return (
    <div data-testid="row">
      <button type="button" aria-label="Go back" title="Back" disabled>
        &lt;
      </button>
      <button
        type="button"
        aria-label="Import cookies from Chrome"
        title="Import this site's cookies from Chrome so you're signed in here too"
      >
        cookie
      </button>
      <button type="button" aria-label="Enter design mode" title="Point at an element to prompt">
        design
      </button>
      <button type="button" aria-label="Hidden one" hidden>
        hidden
      </button>
      <BrowserToolbarTooltips />
    </div>
  );
}

const button = (name: string) => screen.getByRole("button", { name });
const tooltip = () => screen.queryByRole("tooltip");
const wait = async (ms: number) => {
  await act(async () => {
    vi.advanceTimersByTime(ms);
  });
};
const hover = async (el: HTMLElement, x = 12) => {
  await act(async () => {
    fireEvent.pointerMove(el, { clientX: x, clientY: 20, pointerType: "mouse" });
  });
};

beforeEach(() => {
  vi.useFakeTimers();
  render(<Toolbar />);
  box(button("Go back"), 0);
  box(button("Import cookies from Chrome"), 30);
  box(button("Enter design mode"), 60);
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe("BrowserToolbarTooltips", () => {
  it("shows a button's name and what it does after a short rest, instead of its native title", async () => {
    const cookies = button("Import cookies from Chrome");
    await hover(cookies, 40);
    // The native tooltip would show too: its title is held while hovered.
    expect(cookies).not.toHaveAttribute("title");
    expect(tooltip()).toBeNull();
    await wait(OPEN_DELAY_MS);
    expect(tooltip()).toHaveTextContent("Import cookies from Chrome");
    expect(tooltip()).toHaveTextContent("Sign in here with the session you already have in Chrome");
    await act(async () => {
      fireEvent.pointerLeave(screen.getByTestId("row"));
    });
    expect(tooltip()).toBeNull();
    expect(cookies).toHaveAttribute(
      "title",
      "Import this site's cookies from Chrome so you're signed in here too",
    );
  });

  it("uses a button's own title as its hint when that says more than its name", async () => {
    await hover(button("Enter design mode"), 70);
    await wait(OPEN_DELAY_MS);
    expect(tooltip()).toHaveTextContent("Enter design mode");
    expect(tooltip()).toHaveTextContent("Point at an element to prompt");
  });

  it("shows a disabled button's tooltip, found by where the pointer is", async () => {
    // A disabled button gets no pointer events: the move lands on the row.
    await hover(screen.getByTestId("row"), 5);
    await wait(OPEN_DELAY_MS);
    expect(tooltip()).toHaveTextContent("Go back");
    // "Back" says nothing "Go back" doesn't.
    expect(tooltip()?.textContent).toBe("Go back");
  });

  it("shows none for a button moved into the More tools menu", async () => {
    const cookies = button("Import cookies from Chrome");
    cookies.setAttribute("inert", "");
    await hover(cookies, 40);
    await wait(OPEN_DELAY_MS);
    expect(tooltip()).toBeNull();
  });

  it("moves straight to the next button's tooltip once one is showing", async () => {
    await hover(button("Import cookies from Chrome"), 40);
    await wait(OPEN_DELAY_MS);
    await hover(button("Enter design mode"), 70);
    expect(tooltip()).toHaveTextContent("Enter design mode");
  });

  it("closes on a press, and stays closed on the pressed button", async () => {
    const cookies = button("Import cookies from Chrome");
    await hover(cookies, 40);
    await wait(OPEN_DELAY_MS);
    await act(async () => {
      fireEvent.pointerDown(cookies);
    });
    expect(tooltip()).toBeNull();
    await hover(cookies, 41);
    await wait(OPEN_DELAY_MS);
    expect(tooltip()).toBeNull();
  });

  it("closes on Escape", async () => {
    await hover(button("Enter design mode"), 70);
    await wait(OPEN_DELAY_MS);
    await act(async () => {
      fireEvent.keyDown(window, { key: "Escape" });
    });
    expect(tooltip()).toBeNull();
  });

  it("shows at once for keyboard focus, not for a click's", async () => {
    const design = button("Enter design mode");
    await act(async () => {
      design.focus();
    });
    expect(tooltip()).toBeNull();
    design.blur();
    await act(async () => {
      fireEvent.keyDown(window, { key: "Tab" });
      design.focus();
    });
    expect(tooltip()).toHaveTextContent("Enter design mode");
  });

  it("opens above the toolbar, where the desktop's page view can't cover it", async () => {
    await hover(button("Enter design mode"), 70);
    await wait(OPEN_DELAY_MS);
    const content = document.querySelector("[data-slot='tooltip-content']");
    expect(content).toHaveAttribute("data-side", "top");
    // One line while it fits (the tab strip's height above the row), but never wider than the
    // viewport: a long hint wraps there instead of being cut off at the window's edge.
    const text = content?.querySelector("[data-testid='browser-toolbar-tooltip-text']");
    expect(content).toHaveClass("max-w-[calc(100vw-1rem)]");
    expect(text).toHaveClass("flex-wrap");
    expect(text).not.toHaveClass("whitespace-nowrap");
  });

  it("stays solid in the dark theme too, not the theme's translucent popover", async () => {
    await hover(button("Enter design mode"), 70);
    await wait(OPEN_DELAY_MS);
    const content = document.querySelector("[data-slot='tooltip-content']");
    expect(content).toHaveClass("dark:bg-background", "dark:text-foreground");
  });

  it("anchors on the viewport, not inside the row, so a transformed panel can't move it", async () => {
    await hover(button("Enter design mode"), 70);
    await wait(OPEN_DELAY_MS);
    const anchor = screen.getByTestId("browser-toolbar-tooltip-anchor");
    // `position: fixed` inside a transformed ancestor is relative to that ancestor.
    expect(screen.getByTestId("row").contains(anchor)).toBe(false);
    expect(anchor.parentElement).toBe(document.body);
    expect(anchor).toHaveStyle({ left: "60px", top: "10px" });
  });

  it("closes when its button moves into the More tools menu, or doesn't open if it was waiting", async () => {
    const cookies = button("Import cookies from Chrome");
    await hover(cookies, 40);
    await wait(OPEN_DELAY_MS);
    expect(tooltip()).not.toBeNull();
    await act(async () => {
      cookies.setAttribute("inert", "");
    });
    expect(tooltip()).toBeNull();
    cookies.removeAttribute("inert");
    const design = button("Enter design mode");
    await hover(design, 70);
    await act(async () => {
      design.setAttribute("inert", "");
    });
    await wait(OPEN_DELAY_MS);
    expect(tooltip()).toBeNull();
  });

  it("shows at once when keyboard focus lands on the button the pointer is waiting on", async () => {
    const design = button("Enter design mode");
    await hover(design, 70);
    await wait(100);
    expect(tooltip()).toBeNull();
    await act(async () => {
      fireEvent.keyDown(window, { key: "Tab" });
      design.focus();
    });
    expect(tooltip()).toHaveTextContent("Enter design mode");
  });

  it("keeps the held title as the button's accessible description", async () => {
    const cookies = button("Import cookies from Chrome");
    await act(async () => {
      fireEvent.keyDown(window, { key: "Tab" });
      cookies.focus();
    });
    expect(cookies).not.toHaveAttribute("title");
    expect(cookies).toHaveAccessibleDescription(
      "Import this site's cookies from Chrome so you're signed in here too",
    );
    await act(async () => {
      cookies.blur();
    });
    expect(cookies).not.toHaveAttribute("aria-description");
    expect(cookies).toHaveAttribute("title");
  });
});
