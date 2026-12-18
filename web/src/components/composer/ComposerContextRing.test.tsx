import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { version } from "react";

import { TooltipProvider } from "@/components/ui/tooltip";
import { ComposerContextRing, contextUsedPercent } from "./ComposerContextRing";

function renderRing(
  contextWindow: number | null,
  tokensUsed: number | null,
  props: Partial<Parameters<typeof ComposerContextRing>[0]> = {},
) {
  return render(
    <TooltipProvider>
      <ComposerContextRing contextWindow={contextWindow} tokensUsed={tokensUsed} {...props} />
    </TooltipProvider>,
  );
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("ComposerContextRing", () => {
  it("detaches a forwarded cleanup ref", () => {
    const seen: (HTMLButtonElement | null)[] = [];
    const onDetach = vi.fn();
    const { unmount } = renderRing(1000, 123, {
      triggerRef: (element) => {
        seen.push(element);
        return element ? onDetach : undefined;
      },
    });
    const ring = screen.getByTestId("composer-context-ring");
    expect(seen).toEqual([ring]);
    unmount();
    // React 18 calls the ref with null; React 19 calls its cleanup.
    const onReact18 = version.startsWith("18.");
    expect(seen).toEqual(onReact18 ? [ring, null] : [ring]);
    expect(onDetach).toHaveBeenCalledTimes(onReact18 ? 0 : 1);
  });

  it("renders nothing when the context window is unknown or zero", () => {
    expect(renderRing(null, 100).container).toBeEmptyDOMElement();
    expect(renderRing(0, 100).container).toBeEmptyDOMElement();
  });

  it("renders nothing when tokensUsed is unknown", () => {
    expect(renderRing(1000, null).container).toBeEmptyDOMElement();
  });

  it("keeps usage text out of the bar while preserving an accessible percentage", () => {
    renderRing(1000, 123);
    expect(screen.getByTestId("composer-context-ring")).not.toHaveTextContent("12%");
    expect(screen.getByTestId("composer-context-ring")).toHaveClass("shrink-0");
    expect(screen.getByTestId("composer-context-ring")).not.toHaveClass("gap-1");
    expect(screen.getByLabelText("12% of context used")).toBeInTheDocument();
  });

  it("shows the actual context usage in the tooltip", async () => {
    const user = userEvent.setup();
    renderRing(1000, 123);
    await user.tab();
    expect(screen.getByTestId("composer-context-ring")).toHaveFocus();
    expect(await screen.findByText("12% context used")).toBeInTheDocument();
    expect(screen.getByText("123 / 1K tokens")).toHaveClass(
      "text-neutral-400",
      "dark:text-muted-foreground",
    );
  });

  it("keeps the landing tooltip a plain summary with nothing to click", async () => {
    const user = userEvent.setup();
    renderRing(1000, 123);
    await user.tab();
    const headline = await screen.findByText("12% context used");
    expect(headline.tagName).toBe("P");
    expect(headline.closest('[data-slot="tooltip-content"]')).not.toBeNull();
    expect(screen.queryByRole("button", { name: "12% context used" })).not.toBeInTheDocument();
    expect(screen.queryByText("Click for breakdown")).not.toBeInTheDocument();
    expect(screen.getByTestId("composer-context-ring")).not.toHaveAttribute("aria-expanded");
  });

  it("turns the headline into a link in a hover card that holds while the pointer moves in", async () => {
    const onToggleBreakdown = vi.fn();
    const user = userEvent.setup();
    renderRing(1000, 123, { onToggleBreakdown });

    await user.hover(screen.getByTestId("composer-context-ring"));
    const link = await screen.findByRole("button", { name: "12% context used" });
    const card = link.closest<HTMLElement>('[data-slot="hover-card-content"]');
    expect(card).not.toBeNull();
    expect(card).toHaveTextContent("123 / 1K tokens");
    expect(screen.queryByText("Click for breakdown")).not.toBeInTheDocument();
    // Positioned against the ring, not parked off-screen for want of an anchor.
    const wrapper = card?.closest<HTMLElement>("[data-radix-popper-content-wrapper]");
    await waitFor(() => expect(wrapper?.style.transform).not.toContain("-200%"));

    await user.hover(link);
    await new Promise((resolve) => {
      setTimeout(resolve, 250);
    });
    expect(link).toBeInTheDocument();
    await user.click(link);
    expect(onToggleBreakdown).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(link).not.toBeInTheDocument());
  });

  it("opens the hover card from the keyboard and toggles the tray from the ring", async () => {
    const onToggleBreakdown = vi.fn();
    const user = userEvent.setup();
    const { rerender } = renderRing(1000, 123, { onToggleBreakdown });

    await user.tab();
    expect(await screen.findByRole("button", { name: "12% context used" })).toBeInTheDocument();
    const ring = screen.getByTestId("composer-context-ring");
    expect(ring).toHaveAttribute("aria-expanded", "false");
    await user.keyboard("{Enter}");
    expect(onToggleBreakdown).toHaveBeenCalledTimes(1);

    rerender(
      <TooltipProvider>
        <ComposerContextRing
          contextWindow={1000}
          tokensUsed={123}
          onToggleBreakdown={onToggleBreakdown}
          breakdownOpen
        />
      </TooltipProvider>,
    );
    expect(ring).toHaveAttribute("aria-expanded", "true");
    expect(ring).toHaveAttribute("aria-controls", "composer-context-tray");
    // The summary stays quiet while the tray it summarizes is open.
    await user.hover(ring);
    await new Promise((resolve) => {
      setTimeout(resolve, 400);
    });
    expect(screen.queryByText("12% context used")).not.toBeInTheDocument();
  });

  it("shows its hover summary on the next hover after focus returns from its tray", () => {
    vi.useFakeTimers();
    try {
      const ringProps = { contextWindow: 1000, tokensUsed: 123, onToggleBreakdown: vi.fn() };
      const { rerender } = renderRing(1000, 123, { ...ringProps, breakdownOpen: true });
      const ring = screen.getByTestId("composer-context-ring");
      act(() => ring.focus());
      // The tray closes and hands focus back, which keeps the summary from popping up.
      rerender(
        <TooltipProvider>
          <ComposerContextRing {...ringProps} breakdownOpen={false} />
        </TooltipProvider>,
      );
      act(() => {
        vi.advanceTimersByTime(310);
      });
      expect(screen.queryByText("12% context used")).not.toBeInTheDocument();
      fireEvent.pointerEnter(ring, { pointerType: "mouse" });
      act(() => {
        vi.advanceTimersByTime(310);
      });
      expect(screen.getByText("12% context used")).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it.each([
    ["shifts left to stay inside its pane", true, "translate(400px, 702px)"],
    ["stays centered within the window outside a pane", false, "translate(487px, 702px)"],
  ])("%s when the ring sits at the pane's right edge", async (_name, inPane, transform) => {
    const user = userEvent.setup();
    render(
      <TooltipProvider>
        <div data-flyout-boundary={inPane ? "" : undefined} data-testid="pane">
          <ComposerContextRing contextWindow={1000} tokensUsed={123} />
        </div>
      </TooltipProvider>,
    );
    // A 1200px window whose chat pane ends at 600px, beside a Workspace rail.
    vi.spyOn(document.documentElement, "clientWidth", "get").mockReturnValue(1200);
    vi.spyOn(document.documentElement, "clientHeight", "get").mockReturnValue(800);
    const pane = screen.getByTestId("pane");
    vi.spyOn(pane, "getBoundingClientRect").mockReturnValue(new DOMRect(0, 0, 600, 800));
    vi.spyOn(pane, "clientWidth", "get").mockReturnValue(600);
    vi.spyOn(pane, "clientHeight", "get").mockReturnValue(800);
    const popperSize = (size: number) =>
      function (this: HTMLElement) {
        return this.hasAttribute("data-radix-popper-content-wrapper") ? size : 0;
      };
    vi.spyOn(HTMLElement.prototype, "offsetWidth", "get").mockImplementation(popperSize(200));
    vi.spyOn(HTMLElement.prototype, "offsetHeight", "get").mockImplementation(popperSize(50));
    const ring = screen.getByTestId("composer-context-ring");
    vi.spyOn(ring, "getBoundingClientRect").mockReturnValue(new DOMRect(580, 760, 13, 13));
    await user.tab();
    const tooltip = await waitFor(() => {
      const content = document.querySelector<HTMLElement>('[data-slot="tooltip-content"]');
      expect(content?.parentElement?.style.transform).toBe(transform);
      return content;
    });
    expect(tooltip).toHaveAttribute("data-side", "top");
  });

  it("fits the SVG to the painted ring so its padding does not widen the label gap", () => {
    renderRing(1000, 490);
    const svg = screen.getByTestId("composer-context-ring").querySelector("svg");
    expect(svg).toHaveAttribute("viewBox", "1.5 1.5 13 13");
    expect(svg).toHaveAttribute("width", "13");
    expect(svg).toHaveAttribute("height", "13");
  });

  it("clamps over-full usage to 100%", () => {
    renderRing(1000, 4000);
    expect(screen.getByLabelText("100% of context used")).toBeInTheDocument();
    expect(screen.getByTestId("composer-context-ring")).not.toHaveTextContent("100%");
  });

  it("stays grayscale — never warning/destructive — even at high usage", () => {
    // WHY: the bar is ambient status, not an alarm (#7024). A near-full
    // context must not paint the old warning/destructive colors.
    renderRing(1000, 950);
    const ring = screen.getByTestId("composer-context-ring");
    expect(ring).toHaveClass("text-muted-foreground");
    expect(ring.className).not.toMatch(/text-(warning|destructive)/);
  });
});

describe("contextUsedPercent", () => {
  it("rounds usage to a whole percent and clamps it at 100", () => {
    expect(contextUsedPercent(1000, 123)).toBe(12);
    expect(contextUsedPercent(1000, 4000)).toBe(100);
  });

  it("returns null when either figure is unknown or the window is not positive", () => {
    expect(contextUsedPercent(null, 100)).toBeNull();
    expect(contextUsedPercent(0, 100)).toBeNull();
    expect(contextUsedPercent(1000, null)).toBeNull();
  });
});
