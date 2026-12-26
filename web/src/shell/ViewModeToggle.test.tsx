import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ALT_KEY, ARIA_MOD_KEY, MOD_KEY } from "@/components/KeyboardShortcut";
import { DropdownMenu, DropdownMenuContent } from "@/components/ui/dropdown-menu";
import { TooltipProvider } from "@/components/ui/tooltip";
import { ViewModeMenuItems, ViewModeToggle } from "./ViewModeToggle";
import {
  TerminalFirstContextProvider,
  type TerminalFirstContextValue,
} from "./TerminalFirstContext";

const { isMobileMock } = vi.hoisted(() => ({ isMobileMock: vi.fn(() => false) }));
vi.mock("@/hooks/useIsMobileViewport", () => ({
  useIsMobileViewport: () => isMobileMock(),
}));

function makeCtx(overrides: Partial<TerminalFirstContextValue> = {}): TerminalFirstContextValue {
  return {
    isClaudeNative: true,
    isNativeWrapper: true,
    isTerminalFirst: true,
    isShellView: false,
    view: "chat",
    terminalViewKey: null,
    setView: vi.fn(),
    terminalsAvailable: true,
    terminalStartingUp: false,
    ...overrides,
  };
}

function renderToggle(ctx: TerminalFirstContextValue | null) {
  return render(
    <TooltipProvider>
      {ctx ? (
        <TerminalFirstContextProvider value={ctx}>
          <ViewModeToggle />
        </TerminalFirstContextProvider>
      ) : (
        <ViewModeToggle />
      )}
    </TooltipProvider>,
  );
}

/** The Chat segment — icon-only, so it's addressed by its accessible name. */
function chatSegment() {
  return screen.getByRole("button", { name: /^chat view$/i });
}

/** The Terminal segment. Its name doubles as the starting-up explanation. */
function terminalSegment() {
  return screen.getByRole("button", { name: /^terminal (view|is starting up…)$/i });
}

/** Renders the menu-items variant inside an open dropdown so the items mount. */
function renderMenuItems(ctx: TerminalFirstContextValue | null) {
  return render(
    <TooltipProvider>
      <DropdownMenu open>
        <DropdownMenuContent>
          {ctx ? (
            <TerminalFirstContextProvider value={ctx}>
              <ViewModeMenuItems />
            </TerminalFirstContextProvider>
          ) : (
            <ViewModeMenuItems />
          )}
        </DropdownMenuContent>
      </DropdownMenu>
    </TooltipProvider>,
  );
}

beforeEach(() => {
  isMobileMock.mockReturnValue(false);
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("ViewModeToggle", () => {
  it("renders both segments for terminal-first sessions", () => {
    renderToggle(makeCtx());
    expect(screen.getByRole("group", { name: /switch between chat and terminal/i })).toBeVisible();
    expect(chatSegment()).toBeVisible();
    expect(terminalSegment()).toBeVisible();
  });

  it("renders nothing for a non-terminal-first session", () => {
    const { container } = renderToggle(makeCtx({ isTerminalFirst: false }));
    expect(container).toBeEmptyDOMElement();
  });

  it("renders nothing on mobile — the switch folds into the header kebab", () => {
    isMobileMock.mockReturnValue(true);
    const { container } = renderToggle(makeCtx());
    expect(container).toBeEmptyDOMElement();
  });

  it("renders nothing outside a provider", () => {
    const { container } = renderToggle(null);
    expect(container).toBeEmptyDOMElement();
  });

  it("renders nothing while a shell owns the main view (isShellView)", () => {
    const { container } = renderToggle(makeCtx({ isShellView: true, view: "terminal" }));
    expect(container).toBeEmptyDOMElement();
  });

  it("renders in the iOS shell — the header is the switcher's one placement", () => {
    // The native bottom pill below the composer is retired; iOS gets the same
    // header toggle as the web UI.
    (window as unknown as Record<string, unknown>).omnigentNative = { kind: "ios" };
    try {
      renderToggle(makeCtx());
      expect(screen.getByTestId("view-mode-toggle")).toBeVisible();
    } finally {
      delete (window as unknown as Record<string, unknown>).omnigentNative;
    }
  });

  it("presses only the active segment in the chat view", () => {
    renderToggle(makeCtx({ view: "chat" }));
    expect(chatSegment()).toHaveAttribute("aria-pressed", "true");
    expect(terminalSegment()).toHaveAttribute("aria-pressed", "false");
  });

  it("uses the dark segmented-control surface tokens", () => {
    renderToggle(makeCtx({ view: "chat" }));
    expect(screen.getByTestId("view-mode-toggle")).toHaveClass(
      "bg-muted",
      "dark:bg-[var(--segmented-trough-bg)]",
    );
    expect(chatSegment()).toHaveClass(
      "bg-background",
      "dark:border-transparent",
      "dark:bg-[var(--segmented-active-bg)]",
    );
    expect(terminalSegment()).toHaveClass("dark:bg-[var(--segmented-inactive-bg)]");
  });

  it("presses only the active segment in the terminal view", () => {
    renderToggle(makeCtx({ view: "terminal" }));
    expect(terminalSegment()).toHaveAttribute("aria-pressed", "true");
    expect(chatSegment()).toHaveAttribute("aria-pressed", "false");
  });

  it("switches to the terminal view in one click — no menu to open", () => {
    const setView = vi.fn();
    renderToggle(makeCtx({ setView, view: "chat" }));
    fireEvent.click(terminalSegment());
    expect(setView).toHaveBeenCalledWith("terminal");
  });

  it("switches back to the chat view in one click", () => {
    const setView = vi.fn();
    renderToggle(makeCtx({ setView, view: "terminal" }));
    fireEvent.click(chatSegment());
    expect(setView).toHaveBeenCalledWith("chat");
  });

  it("names each segment on hover so the icon-only control is legible", async () => {
    renderToggle(makeCtx({ view: "chat" }));
    expect(chatSegment()).toHaveAttribute("aria-keyshortcuts", `${ARIA_MOD_KEY}+Alt+\\`);
    // Radix opens on a real pointer move over the trigger (the wrapper span),
    // so a bare pointerEnter on the button wouldn't surface the tooltip.
    fireEvent.pointerMove(chatSegment().parentElement!, { pointerType: "mouse" });
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent("Chat view");
    expect(tooltip).toHaveClass("menu-surface", "bg-popover", "text-popover-foreground");
    expect(tooltip).not.toHaveClass("bg-neutral-900", "text-white");
    const keys = Array.from(tooltip.querySelectorAll<HTMLElement>('[data-slot="kbd"]'));
    expect(keys.map((key) => key.textContent)).toEqual([MOD_KEY, ALT_KEY, "\\"]);
    for (const key of keys) {
      expect(key).toHaveClass("bg-muted", "text-muted-foreground");
    }
  });

  it("keeps the Terminal segment usable and shows a spinner while the terminal is coming up", () => {
    const setView = vi.fn();
    renderToggle(makeCtx({ setView, terminalsAvailable: false, terminalStartingUp: true }));
    const terminal = terminalSegment();
    expect(terminal).toBeEnabled();
    expect(terminal).toHaveAccessibleName(/starting up/i);
    expect(terminal.querySelector(".animate-spin")).not.toBeNull();
    fireEvent.click(terminal);
    expect(setView).toHaveBeenCalledWith("terminal");
  });

  it("keeps the Terminal segment usable when the runner is offline", () => {
    const setView = vi.fn();
    renderToggle(makeCtx({ setView, terminalsAvailable: false, terminalStartingUp: false }));
    const terminal = terminalSegment();
    expect(terminal).toBeEnabled();
    expect(terminal.querySelector(".animate-spin")).toBeNull();
    fireEvent.click(terminal);
    expect(setView).toHaveBeenCalledWith("terminal");
  });

  it("leaves the Chat segment usable while the terminal is unavailable", () => {
    const setView = vi.fn();
    renderToggle(makeCtx({ setView, terminalsAvailable: false, view: "terminal" }));
    fireEvent.click(chatSegment());
    expect(setView).toHaveBeenCalledWith("chat");
  });
});

describe("ViewModeToggle in the chat pane's strip", () => {
  function renderPaneToggle(ctx: TerminalFirstContextValue) {
    return render(
      <TooltipProvider>
        <TerminalFirstContextProvider value={ctx}>
          <ViewModeToggle variant="pane" />
        </TerminalFirstContextProvider>
      </TooltipProvider>,
    );
  }

  it("draws a recessed track sized to the strip's row, with the active segment lit", () => {
    renderPaneToggle(makeCtx({ view: "terminal" }));
    const track = screen.getByRole("group", { name: "Switch between chat and terminal" });
    expect(track).toHaveAttribute("data-variant", "pane");
    expect(track).toHaveClass("view-mode-track");
    expect(track).not.toHaveClass("w-[74px]");
    expect(terminalSegment()).toHaveAttribute("data-active");
    expect(terminalSegment()).toHaveClass("view-mode-segment", "h-5");
    expect(chatSegment()).not.toHaveAttribute("data-active");
  });

  it("switches views as the header's switch does", () => {
    const ctx = makeCtx();
    renderPaneToggle(ctx);
    fireEvent.click(terminalSegment());
    expect(ctx.setView).toHaveBeenCalledWith("terminal");
  });
});

describe("ViewModeMenuItems", () => {
  it("renders Chat and Terminal entries for terminal-first sessions", () => {
    renderMenuItems(makeCtx());
    expect(screen.getByTestId("view-mode-menu-chat")).toBeVisible();
    expect(screen.getByTestId("view-mode-menu-terminal")).toBeVisible();
  });

  it("renders nothing for a non-terminal-first session", () => {
    renderMenuItems(makeCtx({ isTerminalFirst: false }));
    expect(screen.queryByTestId("view-mode-menu-chat")).toBeNull();
  });

  it("renders nothing while a shell owns the main view", () => {
    renderMenuItems(makeCtx({ isShellView: true, view: "terminal" }));
    expect(screen.queryByTestId("view-mode-menu-chat")).toBeNull();
  });

  it("switches to the terminal view when its entry is chosen", () => {
    const setView = vi.fn();
    renderMenuItems(makeCtx({ setView, view: "chat" }));
    fireEvent.click(screen.getByTestId("view-mode-menu-terminal"));
    expect(setView).toHaveBeenCalledWith("terminal");
  });

  it("switches back to the chat view when its entry is chosen", () => {
    const setView = vi.fn();
    renderMenuItems(makeCtx({ setView, view: "terminal" }));
    fireEvent.click(screen.getByTestId("view-mode-menu-chat"));
    expect(setView).toHaveBeenCalledWith("chat");
  });

  it("shows a spinner on the Terminal entry while the terminal is coming up", () => {
    renderMenuItems(makeCtx({ terminalsAvailable: false, terminalStartingUp: true }));
    const terminal = screen.getByTestId("view-mode-menu-terminal");
    expect(terminal).toHaveTextContent(/starting up/i);
    expect(terminal.querySelector(".animate-spin")).not.toBeNull();
  });
});

describe("ViewModeToggle with a desktop", () => {
  afterEach(cleanup);

  function desktopSegment() {
    return screen.getByRole("button", { name: /^desktop view$/i });
  }

  it("adds a Desktop segment only when the session offers it", () => {
    renderToggle(makeCtx({ availableViews: ["chat", "terminal", "desktop"] }));
    expect(desktopSegment()).toBeTruthy();
    cleanup();
    renderToggle(makeCtx());
    expect(screen.queryByRole("button", { name: /^desktop view$/i })).toBeNull();
  });

  it("shows Chat and Desktop for a session without a terminal view", () => {
    renderToggle(makeCtx({ isTerminalFirst: false, availableViews: ["chat", "desktop"] }));
    expect(chatSegment()).toBeTruthy();
    expect(desktopSegment()).toBeTruthy();
    expect(screen.queryByRole("button", { name: /^terminal view$/i })).toBeNull();
  });

  it("presses Desktop while it's shown and switches to it in one click", () => {
    const setView = vi.fn();
    renderToggle(
      makeCtx({ view: "desktop", availableViews: ["chat", "terminal", "desktop"], setView }),
    );
    expect(desktopSegment().getAttribute("aria-pressed")).toBe("true");
    expect(chatSegment().getAttribute("aria-pressed")).toBe("false");
    fireEvent.click(chatSegment());
    expect(setView).toHaveBeenCalledWith("chat");
  });

  it("lists Desktop in the mobile menu", () => {
    const setView = vi.fn();
    renderMenuItems(
      makeCtx({ availableViews: ["chat", "desktop"], isTerminalFirst: false, setView }),
    );
    fireEvent.click(screen.getByTestId("view-mode-menu-desktop"));
    expect(setView).toHaveBeenCalledWith("desktop");
  });
});
