// Close (⌘W, or the File menu's Close) with focus in a split's pane closes that pane before the
// workspace tab or the session; the agent's pane stays and says so.

import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { resetDesktopCommandsForTests, useDesktopCommand } from "@/lib/desktopCommands";
import type { TerminalSplitState } from "@/lib/paneSplitLayout";
import { TERMINAL_SURFACE_ATTRIBUTE } from "@/lib/paneSurfaces";
import type { PaneCommands } from "@/shell/terminalPaneActions";
import type { SplitTarget } from "@/shell/terminalSplitTarget";

import {
  AGENT_PANE_CLOSE_HINT,
  resetPanePaletteOwnerForTests,
  useTerminalPaneHotkeys,
} from "./useTerminalPaneHotkeys";

const toast = vi.hoisted(() => vi.fn());
vi.mock("@/components/ui/toast", () => ({ showToast: toast }));

type CommandListener = (event: {
  command: string;
  browserViewId: string | null;
  closingQuits: boolean;
  quitDetail: string | null;
}) => void;
let listener: CommandListener | null = null;

/** A desktop shell that delivers menu commands to the page, as the Mac app does. */
function installShell(): void {
  (window as unknown as Record<string, unknown>).omnigentDesktop = {
    kind: "electron",
    setBadgeCount: () => {},
    notify: async () => false,
    onDesktopCommand: (callback: CommandListener) => {
      listener = callback;
      return () => {};
    },
    setDesktopCommandState: () => {},
  };
}

function close(browserViewId: string | null = null): void {
  act(() => listener?.({ command: "close", browserViewId, closingQuits: false, quitDetail: null }));
}

const SPLIT: TerminalSplitState = {
  layout: { axis: "columns", ratio: 0.5, children: ["agent", "shell"] },
  focusedKey: "agent",
};

function setup({ lone = false, layout = SPLIT } = {}) {
  const split: TerminalSplitState | undefined = lone ? undefined : layout;
  const panes = document.createElement("div");
  panes.innerHTML = `
    <div data-terminal-pane="agent">
      <div ${TERMINAL_SURFACE_ATTRIBUTE}><textarea data-testid="agent"></textarea></div>
      <div data-chat-pane-body="session"><textarea data-testid="composer"></textarea></div>
    </div>
    <div data-terminal-pane="shell">
      <div ${TERMINAL_SURFACE_ATTRIBUTE}><textarea data-testid="shell"></textarea></div>
    </div>
    <div data-terminal-pane="app:files">
      <button type="button" data-testid="app-toolbar">Files</button>
    </div>`;
  const outside = document.createElement("input");
  document.body.append(panes, outside);
  let state = split;
  const target: SplitTarget = {
    id: "close-keys",
    read: () => state,
    update: (update) => {
      state = update(state);
    },
  };
  const actions: PaneCommands = {
    canSplit: true,
    splitting: false,
    closingSplit: false,
    splitPane: vi.fn(),
    canClosePane: (key) => key !== "agent",
    closePane: vi.fn(),
  };
  // What answers below a focused pane: the workspace tabs (10), then leaving the session (0).
  const tabs = vi.fn(() => false);
  const session = vi.fn(() => true);
  renderHook(() => {
    useTerminalPaneHotkeys({
      target,
      enabled: true,
      split,
      singlePaneKey: "agent",
      chatPane: { key: "agent", sessionId: "session" },
      actions,
      panesRef: { current: panes },
    });
    useDesktopCommand("close", tabs, { priority: 10 });
    useDesktopCommand("close", session);
  });
  const focus = (id: string) =>
    act(() => panes.querySelector<HTMLElement>(`[data-testid='${id}']`)!.focus());
  return { actions, tabs, session, focus, outside };
}

beforeEach(() => {
  listener = null;
  toast.mockClear();
  installShell();
  vi.spyOn(navigator, "platform", "get").mockReturnValue("MacIntel");
});

afterEach(() => {
  vi.restoreAllMocks();
  resetDesktopCommandsForTests();
  resetPanePaletteOwnerForTests();
  delete (window as unknown as Record<string, unknown>).omnigentDesktop;
  document.body.replaceChildren();
});

describe("Close in a split's panes", () => {
  it("closes the shell pane that has the keyboard, before the tabs or the session", () => {
    const { actions, tabs, session, focus } = setup();
    focus("shell");
    close();
    expect(actions.closePane).toHaveBeenCalledExactlyOnceWith("shell");
    expect(tabs).not.toHaveBeenCalled();
    expect(session).not.toHaveBeenCalled();
  });

  it("closes an app pane with focus anywhere in it, its toolbar too", () => {
    const { actions, session, focus } = setup({
      layout: {
        layout: { axis: "columns", ratio: 0.5, children: ["agent", "app:files"] },
        focusedKey: "agent",
      },
    });
    focus("app-toolbar");
    close();
    expect(actions.closePane).toHaveBeenCalledExactlyOnceWith("app:files");
    expect(session).not.toHaveBeenCalled();
  });

  it("keeps the agent's pane and says why, closing nothing behind it", () => {
    const { actions, tabs, session, focus } = setup();
    focus("agent");
    close();
    expect(actions.closePane).not.toHaveBeenCalled();
    expect(toast).toHaveBeenCalledExactlyOnceWith(AGENT_PANE_CLOSE_HINT);
    expect(tabs).not.toHaveBeenCalled();
    expect(session).not.toHaveBeenCalled();
  });

  it.each([
    ["the chat's composer", "composer", null],
    ["a field outside the panes", "outside", null],
    ["a focused embedded web page", "shell", "browser-tab:s:t"],
  ] as const)("passes Close on from %s", (_case, focused, browserViewId) => {
    const { actions, tabs, session, focus, outside } = setup();
    if (focused === "outside") act(() => outside.focus());
    else focus(focused);
    close(browserViewId);
    expect(actions.closePane).not.toHaveBeenCalled();
    expect(tabs).toHaveBeenCalledOnce();
    expect(session).toHaveBeenCalledOnce();
  });

  it("passes Close on from a lone pane, which has nothing to close before its tab", () => {
    const { actions, session, focus } = setup({ lone: true });
    focus("shell");
    close();
    expect(actions.closePane).not.toHaveBeenCalled();
    expect(session).toHaveBeenCalledOnce();
  });
});
