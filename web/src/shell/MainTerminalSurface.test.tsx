import type * as UseTerminalsModule from "@/hooks/useTerminals";

import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { type ReactNode, useEffect } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { readSessionWorkspaceState } from "@/lib/sessionWorkspaceState";

import { MainTerminalSurface } from "./MainTerminalSurface";
import {
  TerminalFirstContextProvider,
  type TerminalFirstContextValue,
} from "./TerminalFirstContext";
import { TerminalSplitControls } from "./TerminalSplitControls";
import { useMainOwnedTerminalKeys } from "./terminalPlacement";

// What the panes view's gate reads: the tabs sidebar on a desktop window.
const gate = vi.hoisted(() => ({ panesView: false }));
vi.mock("./useTabsSidebar", () => ({ useTabsSidebar: () => gate.panesView }));
vi.mock("@/hooks/useIsMobileViewport", () => ({ useIsMobileViewport: () => false }));
// The session's agent terminal and declared shells, for the header's split controls.
const AGENT = { id: "terminal_claude_main", name: "claude", session: "main", running: true };
const BASH = { id: "terminal_bash_u-1", name: "bash", session: "u-1", running: true };
const shells = vi.hoisted(() => ({ createTerminal: vi.fn() }));
vi.mock("@/hooks/useAgents", () => ({
  useSessionAgent: () => ({ data: { terminals: ["bash"] } }),
}));
vi.mock("@/hooks/useTerminals", async (importOriginal) => ({
  ...(await importOriginal<typeof UseTerminalsModule>()),
  useTerminals: () => ({ terminals: [AGENT] }),
  useCreateTerminal: () => ({ launch: shells.createTerminal, isPending: false }),
  useDeleteTerminal: () => ({ mutate: vi.fn(), isPending: false }),
}));
// `shown` is the Floating panes corners; `layout` is the floating design, with either corners.
const floating = vi.hoisted(() => ({ shown: false, layout: false }));
vi.mock("./useFloatingPanes", () => ({
  useFloatingPanesShown: () => floating.shown,
  useFloatingLayoutShown: () => floating.layout,
}));
// Each view reports the props it was given; the Terminal view also reports showing a shell.
vi.mock("./MainTerminalView", () => ({
  MainTerminalView: (props: { onShownTerminalKeys?: (keys: readonly string[]) => void }) => {
    const { onShownTerminalKeys } = props;
    useEffect(() => onShownTerminalKeys?.(["shell:s"]), [onShownTerminalKeys]);
    return <div data-testid="terminal-view" data-props={JSON.stringify(props)} />;
  },
}));
const loaded = vi.hoisted(() => ({ panesView: false, fails: false }));
vi.mock("./SplitPanesMainView", () => {
  loaded.panesView = true;
  return {
    SplitPanesMainView: (props: object) => {
      if (loaded.fails) throw new Error("panes view failed");
      return <div data-testid="panes-view" data-props={JSON.stringify(props)} />;
    },
  };
});

const propsOf = (testId: string) =>
  JSON.parse(screen.getByTestId(testId).dataset.props ?? "{}") as Record<string, unknown>;

function Surface() {
  return (
    <MainTerminalSurface
      conversationId="conv_surface"
      initialTerminalKey={null}
      visible
      readOnly={false}
      splittable
      chatShown
    />
  );
}

afterEach(() => {
  gate.panesView = false;
  shells.createTerminal.mockReset();
  floating.shown = false;
  floating.layout = false;
  loaded.fails = false;
  vi.restoreAllMocks();
});

describe("MainTerminalSurface", () => {
  it("shows the Terminal view as before where the panes view is off, never loading it", () => {
    render(<Surface />);
    expect(screen.queryByTestId("panes-view")).toBeNull();
    expect(loaded.panesView).toBe(false);
    expect(propsOf("terminal-view")).toEqual({
      conversationId: "conv_surface",
      initialTerminalKey: null,
      visible: true,
      readOnly: false,
      splittable: true,
    });
  });

  it("loads the panes view where it's on, told whether Chat shows and never the old splits", async () => {
    gate.panesView = true;
    render(<Surface />);
    // Nothing shows while it loads, so no terminal attaches before the panes do.
    expect(screen.queryByTestId("terminal-view")).toBeNull();
    await screen.findByTestId("panes-view");
    expect(screen.queryByTestId("terminal-view")).toBeNull();
    expect(propsOf("panes-view")).toEqual({
      conversationId: "conv_surface",
      initialTerminalKey: null,
      visible: true,
      readOnly: false,
      chatShown: true,
      cards: false,
      floatingLayout: false,
    });
  });

  it("draws the panes as cards where the panes float", async () => {
    gate.panesView = true;
    floating.shown = true;
    render(<Surface />);
    await screen.findByTestId("panes-view");
    expect(propsOf("panes-view")).toMatchObject({ cards: true });
  });

  it("keeps the floating design's behavior with sharp corners, drawing no cards", async () => {
    gate.panesView = true;
    floating.layout = true;
    render(<Surface />);
    await screen.findByTestId("panes-view");
    expect(propsOf("panes-view")).toMatchObject({ cards: false, floatingLayout: true });
  });

  it("falls back to the Terminal view when the panes view fails, leaving the page as it is", async () => {
    gate.panesView = true;
    loaded.fails = true;
    vi.spyOn(console, "error").mockImplementation(() => {});
    render(<Surface />);
    await screen.findByTestId("terminal-view");
    expect(screen.queryByTestId("panes-view")).toBeNull();
    expect(propsOf("terminal-view")).toMatchObject({
      conversationId: "conv_surface",
      splittable: true,
    });
  });

  it("keeps the header's splits for the Terminal view a failed panes view falls back to", async () => {
    gate.panesView = true;
    vi.spyOn(console, "error").mockImplementation(() => {});
    shells.createTerminal.mockImplementation((_shell: string, { onOpen }) => onOpen(BASH));
    const terminalFirst = {
      isTerminalFirst: true,
      isShellView: false,
      view: "terminal",
    } as TerminalFirstContextValue;
    const page = (surface: ReactNode) => (
      <CapabilitiesProvider
        info={{
          ...FALLBACK_SERVER_INFO,
          features: { splittable_terminal_view_ui: true, workspace_sidebar_v2: true },
        }}
      >
        <TerminalFirstContextProvider value={terminalFirst}>
          <TooltipProvider>
            <TerminalSplitControls conversationId="conv_surface" />
            {surface}
          </TooltipProvider>
        </TerminalFirstContextProvider>
      </CapabilitiesProvider>
    );
    // The panes view splits from its panes, so the header offers none.
    const view = render(page(<Surface />));
    await screen.findByTestId("panes-view");
    expect(screen.queryByRole("button", { name: "Split right" })).toBeNull();
    view.unmount();

    loaded.fails = true;
    render(page(<Surface />));
    await screen.findByTestId("terminal-view");
    const splitRight = await screen.findByRole("button", { name: "Split right" });
    // Radix menus open on pointerdown, not click.
    fireEvent.pointerDown(splitRight, { button: 0 });
    fireEvent.click(await screen.findByRole("menuitem", { name: "bash (default)" }));
    expect(shells.createTerminal).toHaveBeenCalledWith("bash", expect.anything());
    await waitFor(() =>
      expect(readSessionWorkspaceState("conv_surface").terminalSplit).toEqual({
        layout: {
          axis: "columns",
          ratio: 0.5,
          children: ["terminal:terminal_claude_main", "terminal:terminal_bash_u-1"],
        },
        focusedKey: "terminal:terminal_bash_u-1",
      }),
    );
  });

  it("tells the sidebar which shells the fallback shows, until it unmounts", async () => {
    gate.panesView = true;
    loaded.fails = true;
    vi.spyOn(console, "error").mockImplementation(() => {});
    const NO_SPLIT = new Set<string>();
    let owned: ReadonlySet<string> = new Set();
    function Sidebar() {
      owned = useMainOwnedTerminalKeys("conv_surface", { splitMembers: NO_SPLIT });
      return null;
    }
    const view = render(
      <>
        <Surface />
        <Sidebar />
      </>,
    );
    await screen.findByTestId("terminal-view");
    expect([...owned]).toEqual(["shell:s"]);
    view.rerender(<Sidebar />);
    expect([...owned]).toEqual([]);
  });
});
