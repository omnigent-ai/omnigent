import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import { ComposerContextRing, contextUsedPercent } from "./ComposerContextRing";

function renderRing(contextWindow: number | null, tokensUsed: number | null) {
  return render(
    <TooltipProvider>
      <ComposerContextRing contextWindow={contextWindow} tokensUsed={tokensUsed} />
    </TooltipProvider>,
  );
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("ComposerContextRing", () => {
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
