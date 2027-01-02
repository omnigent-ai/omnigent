import { act, cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";

import {
  KeyboardShortcutsDialog,
  KeyboardShortcutsList,
  openKeyboardShortcuts,
} from "./KeyboardShortcutsDialog";
import { writeAlwaysSteer } from "@/lib/alwaysSteerPreferences";
import { COMPOSER_SEND_SHORTCUT_STORAGE_KEY } from "@/lib/composerSendShortcutPreferences";
import { authenticatedFetch } from "@/lib/identity";
import type * as IdentityModule from "@/lib/identity";
import { mountKeystrokeSurface } from "@/test/keystrokeSurfaces";
import { renderWithQueryClient } from "@/test/renderWithQueryClient";
import { useMarkPanesViewFallback } from "@/shell/panesViewGate";
import { useChatStore } from "@/store/chatStore";

// The pinned-session row shows in both shells; only its chord differs (Alt in
// the browser). Default the mock to browser (false); flip per-test for native.
const isNativeShell = vi.fn(() => false);
const isElectronShell = vi.fn(() => false);
const supportsBrowser = vi.fn(() => false);
const supportsDesktopCommands = vi.fn(() => false);
const contentSearchEnabled = vi.fn(() => false);
const gridsEnabled = vi.fn(() => false);
const splitTerminalEnabled = vi.fn(() => false);
const panesViewEnabled = vi.fn(() => false);
const siblingSessionsEnabled = vi.fn(() => false);
const quickPickEnabled = vi.fn(() => false);
const mainSessionEnabled = vi.fn(() => false);
vi.mock("@/lib/CapabilitiesContext", () => ({
  useServerInfo: () => ({
    sibling_sessions: siblingSessionsEnabled(),
    features: {
      workspace_content_search: contentSearchEnabled(),
      grid_sessions_display_ui: gridsEnabled(),
      splittable_terminal_view_ui: splitTerminalEnabled(),
      workspace_sidebar_v2: panesViewEnabled(),
      quick_pick_palette: quickPickEnabled(),
      main_session: mainSessionEnabled(),
    },
  }),
}));
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  authenticatedFetch: vi.fn(),
}));
vi.mock("@/lib/nativeBridge", () => ({
  isNativeShell: () => isNativeShell(),
  isElectronShell: () => isElectronShell(),
  supportsBrowser: () => supportsBrowser(),
  supportsDesktopCommands: () => supportsDesktopCommands(),
  shellRoutesDesktopCommands: () => false,
  // DialogContent (rendered here) reads isIOSShell to size modals for the iOS
  // keyboard; this suite exercises the browser path, so it's always false.
  isIOSShell: () => false,
  // The panes view's gate reads these; this suite is a desktop browser.
  isAndroidShell: () => false,
}));

beforeEach(() => {
  isNativeShell.mockReturnValue(false);
  isElectronShell.mockReturnValue(false);
  supportsBrowser.mockReturnValue(false);
  supportsDesktopCommands.mockReturnValue(false);
  contentSearchEnabled.mockReturnValue(false);
  gridsEnabled.mockReturnValue(false);
  splitTerminalEnabled.mockReturnValue(false);
  panesViewEnabled.mockReturnValue(false);
  siblingSessionsEnabled.mockReturnValue(false);
  quickPickEnabled.mockReturnValue(false);
  mainSessionEnabled.mockReturnValue(false);
  localStorage.clear();
});
afterEach(() => {
  cleanup();
  localStorage.clear();
  vi.restoreAllMocks();
});

// jsdom's navigator is non-mac, so the modifier glyph renders as "Ctrl".
function toggleViaHotkey() {
  fireEvent.keyDown(window, { key: "/", ctrlKey: true });
}

function keysFor(label: string): string[] {
  const row = screen.getByText(label).closest("li");
  expect(row).toBeTruthy();
  return Array.from(row!.querySelectorAll('[data-slot="kbd"]')).map((key) => key.textContent ?? "");
}

describe("KeyboardShortcutsList composer rows", () => {
  it("shows Enter to send and Shift+Enter or Alt+Enter for a new line by default", () => {
    renderWithQueryClient(<KeyboardShortcutsList />);

    expect(keysFor("Send message")).toEqual(["↵"]);
    expect(keysFor("New line in message")).toEqual(["⇧", "↵", "Alt", "↵"]);
    expect(screen.getByText("New line in message").closest("li")).toHaveTextContent("⇧↵orAlt↵");
  });

  it("shows Ctrl+Enter to send and Enter for a new line in alternate mode", () => {
    localStorage.setItem(COMPOSER_SEND_SHORTCUT_STORAGE_KEY, "true");
    renderWithQueryClient(<KeyboardShortcutsList />);

    expect(keysFor("Send message")).toEqual(["Ctrl", "↵"]);
    expect(keysFor("New line in message")).toEqual(["↵"]);
  });

  it("advertises the ⌘↵ composer chords in the mobile layout", () => {
    const matchMedia = window.matchMedia;
    vi.spyOn(window, "matchMedia").mockImplementation((query) => ({
      ...matchMedia(query),
      matches: query.includes("max-width"),
    }));
    renderWithQueryClient(<KeyboardShortcutsList />);

    // Plain Enter is a newline there and an attached keyboard's Mod+Enter sends.
    expect(screen.getByText("Send message")).toBeDefined();
    expect(screen.getByText("New line in message")).toBeDefined();
  });
});

describe("KeyboardShortcutsList in the Main session", () => {
  afterEach(() => {
    vi.mocked(authenticatedFetch).mockReset();
    useChatStore.setState({ conversationId: null });
  });

  it("describes Mod+Enter as queueing there with Always steer off, and not in another session", async () => {
    writeAlwaysSteer(false);
    mainSessionEnabled.mockReturnValue(true);
    vi.mocked(authenticatedFetch).mockResolvedValue(Response.json({ session_id: "conv_main" }));
    useChatStore.setState({ conversationId: "conv_main" });
    renderWithQueryClient(<KeyboardShortcutsList />);
    expect(await screen.findByText("Queue message until the agent finishes")).toBeTruthy();
    expect(screen.queryByText("Send now, with all queued messages")).toBeNull();

    // Main is known now; another open session follows the preference.
    act(() => useChatStore.setState({ conversationId: "conv_other" }));
    expect(screen.getByText("Send now, with all queued messages")).toBeTruthy();
    expect(screen.queryByText("Queue message until the agent finishes")).toBeNull();
  });
});

describe("KeyboardShortcutsList settings layout", () => {
  it("groups shortcut rows into settings cards", () => {
    renderWithQueryClient(
      <MemoryRouter>
        <KeyboardShortcutsList variant="settings" />
      </MemoryRouter>,
    );

    const heading = screen.getByRole("heading", { name: "General" });
    const list = heading.closest("section")?.querySelector("ul");
    expect(heading.closest("section")?.parentElement).toHaveClass("gap-10");
    expect(heading).toHaveClass("text-ui", "text-foreground");
    expect(list).toHaveClass("rounded-xl", "border-border", "bg-card");
  });
});

describe("KeyboardShortcutsDialog", () => {
  it("shows the workspace search shortcut only when the feature is enabled", () => {
    const { rerender } = renderWithQueryClient(<KeyboardShortcutsList />);
    expect(screen.queryByText("Search workspace contents")).toBeNull();
    expect(keysFor("Select a workspace tab")).toContain("1…4");
    contentSearchEnabled.mockReturnValue(true);
    rerender(<KeyboardShortcutsList />);
    expect(keysFor("Search workspace contents")).toEqual(["Ctrl", "⇧", "F"]);
    expect(keysFor("Select a workspace tab")).toContain("1…5");
  });

  it("shows pane shortcuts only for the enabled grid and split-terminal features", () => {
    const { rerender } = renderWithQueryClient(<KeyboardShortcutsList />);
    expect(screen.queryByText("Panes")).toBeNull();
    gridsEnabled.mockReturnValue(true);
    rerender(<KeyboardShortcutsList />);
    expect(keysFor("Focus next pane")).toEqual(["Ctrl", "Alt", "⇧", "]"]);
    expect(screen.queryByText("Split terminal right")).toBeNull();
    gridsEnabled.mockReturnValue(false);
    splitTerminalEnabled.mockReturnValue(true);
    rerender(<KeyboardShortcutsList />);
    expect(keysFor("Focus previous pane")).toEqual(["Ctrl", "Alt", "⇧", "["]);
    expect(keysFor("Split terminal right")).toEqual(["Ctrl", "Alt", "⇧", "\\"]);
    expect(keysFor("Split terminal down")).toEqual(["Ctrl", "Alt", "-"]);
  });

  it("leaves the classic Split terminal keys out where the panes view splits with its own", () => {
    splitTerminalEnabled.mockReturnValue(true);
    panesViewEnabled.mockReturnValue(true);
    renderWithQueryClient(<KeyboardShortcutsList />);
    expect(screen.queryByText("Split terminal right")).toBeNull();
    expect(screen.queryByText("Split terminal down")).toBeNull();
    // The panes view still moves between its panes with these.
    expect(keysFor("Focus next pane")).toEqual(["Ctrl", "Alt", "⇧", "]"]);
  });

  it("lists the classic Split terminal keys again where the open session's panes view fell back", () => {
    splitTerminalEnabled.mockReturnValue(true);
    panesViewEnabled.mockReturnValue(true);
    useChatStore.setState({ conversationId: "conv_fallback" });
    function FallbackShown() {
      useMarkPanesViewFallback("conv_fallback");
      return null;
    }
    renderWithQueryClient(
      <>
        <FallbackShown />
        <KeyboardShortcutsList />
      </>,
    );
    expect(keysFor("Split terminal right")).toEqual(["Ctrl", "Alt", "⇧", "\\"]);
    useChatStore.setState({ conversationId: null });
  });

  it("advertises the session-search chord without taking the Print shortcut", () => {
    renderWithQueryClient(<KeyboardShortcutsList />);
    expect(keysFor("Find a session by name")).toEqual(["Ctrl", "Alt", "S"]);
  });

  it("shows Add nested agent only when sibling sessions are available", () => {
    const { rerender } = renderWithQueryClient(<KeyboardShortcutsList />);
    expect(screen.queryByText("Add nested agent")).toBeNull();
    siblingSessionsEnabled.mockReturnValue(true);
    rerender(<KeyboardShortcutsList />);
    expect(keysFor("Add nested agent")).toEqual(["Ctrl", "Alt", "A"]);
  });

  it("keeps native new-session keys and updates the Settings reference", () => {
    const settingsList = () => (
      <MemoryRouter>
        <KeyboardShortcutsList variant="settings" />
      </MemoryRouter>
    );
    const { rerender } = renderWithQueryClient(settingsList());
    expect(keysFor("Start a new session")).toEqual(["Ctrl", "Shift", "O"]);
    isNativeShell.mockReturnValue(true);
    rerender(settingsList());
    expect(keysFor("Start a new session")).toEqual(["Ctrl", "N"]);
    expect(keysFor("Toggle conversations sidebar")).toEqual(["Ctrl", "B"]);
    expect(keysFor("Toggle workspace sidebar")).toEqual(["Ctrl", "⇧", "B"]);
  });

  it("renders nothing until opened", () => {
    renderWithQueryClient(<KeyboardShortcutsDialog />);
    expect(screen.queryByText("Send message")).toBeNull();
  });

  it("opens on the modifier+/ hotkey and lists one shortcut from each group", () => {
    renderWithQueryClient(<KeyboardShortcutsDialog />);
    toggleViaHotkey();

    expect(screen.getByText("Keyboard shortcuts")).toBeTruthy();
    // General / In chats / Navigation / View / Slash commands — one each.
    expect(screen.getByText("Start a new session")).toBeTruthy();
    expect(keysFor("Start a new session")).toEqual(["Ctrl", "Shift", "O"]);
    expect(screen.getByText("Open command palette")).toBeTruthy();
    expect(keysFor("Open Settings")).toEqual(["Ctrl", "Alt", ","]);
    expect(keysFor("Rename current session")).toEqual(["Ctrl", "Alt", "R"]);
    expect(keysFor("Mark current session unread or read")).toEqual(["Ctrl", "Alt", "U"]);
    expect(screen.getByText("Show keyboard shortcuts")).toBeTruthy();
    expect(screen.getByText("Send message")).toBeTruthy();
    expect(keysFor("Open model picker")).toEqual(["Ctrl", "⇧", "M"]);
    expect(keysFor("Cycle permission mode (in session)")).toEqual(["⇧", "Tab"]);
    expect(screen.getByText("Recall previous prompt")).toBeTruthy();
    // A browser tab keeps its own Back and Forward.
    expect(screen.queryByText("Go back")).toBeNull();
    expect(screen.queryByText("Go forward")).toBeNull();
    expect(keysFor("Toggle Chat / Terminal view")).toEqual(["Ctrl", "Alt", "\\"]);
    expect(screen.getByText("Toggle conversations sidebar")).toBeTruthy();
    expect(screen.getByText("Toggle workspace sidebar")).toBeTruthy();
    expect(screen.queryByText("Open a new browser tab")).toBeNull();
    expect(screen.getByText("Open a new shell")).toBeTruthy();
    expect(keysFor("Toggle conversations sidebar")).toEqual(["Ctrl", "Alt", "["]);
    expect(keysFor("Toggle workspace sidebar")).toEqual(["Ctrl", "Alt", "]"]);
    // Ctrl+digit opens sidebar sessions off macOS, so the tab chord takes Alt.
    expect(keysFor("Select a workspace tab")).toEqual(["Alt", "1…4"]);
    expect(screen.getByText("Navigate suggestions")).toBeTruthy();
  });

  it("shows the Browser shortcut only when the desktop menu owns ⌘T", () => {
    const { rerender } = renderWithQueryClient(<KeyboardShortcutsList />);
    expect(screen.queryByText("Open a new browser tab")).toBeNull();

    supportsBrowser.mockReturnValue(true);
    rerender(<KeyboardShortcutsList />);
    expect(screen.queryByText("Open a new browser tab")).toBeNull();

    supportsDesktopCommands.mockReturnValue(true);
    rerender(<KeyboardShortcutsList />);
    expect(keysFor("Open a new browser tab")).toEqual(["Ctrl", "T"]);
  });

  it("leaves Ctrl+/ to a focused terminal", () => {
    renderWithQueryClient(<KeyboardShortcutsDialog />);
    const { surface, input } = mountKeystrokeSurface("xterm");

    fireEvent.keyDown(input, { key: "/", ctrlKey: true });

    expect(screen.queryByText("Keyboard shortcuts")).toBeNull();
    surface.remove();
  });

  it("still opens on ⌘/ from a focused terminal on macOS, where xterm drops ⌘ chords", () => {
    vi.spyOn(navigator, "platform", "get").mockReturnValue("MacIntel");
    renderWithQueryClient(<KeyboardShortcutsDialog />);
    const { surface, input } = mountKeystrokeSurface("xterm");

    fireEvent.keyDown(input, { key: "/", metaKey: true });

    expect(screen.getByText("Keyboard shortcuts")).toBeTruthy();
    surface.remove();
  });

  it("toggles closed on a second hotkey press", async () => {
    renderWithQueryClient(<KeyboardShortcutsDialog />);
    toggleViaHotkey();
    expect(screen.getByText("Send message")).toBeTruthy();

    toggleViaHotkey();
    await waitFor(() => expect(screen.queryByText("Send message")).toBeNull());
  });

  it("opens when openKeyboardShortcuts() is dispatched (menu entry path)", async () => {
    renderWithQueryClient(<KeyboardShortcutsDialog />);
    openKeyboardShortcuts();
    // The event dispatch isn't wrapped in act(), so wait for the re-render.
    expect(await screen.findByText("Send message")).toBeTruthy();
  });

  it("shows the pinned-session shortcut with the Alt chord in a plain browser", () => {
    renderWithQueryClient(<KeyboardShortcutsDialog />);
    toggleViaHotkey();
    const row = screen.getByText("Jump to a sidebar session (1–9)").closest("li");
    expect(row).toBeTruthy();
    // Browser chord adds Alt (jsdom navigator is non-mac → "Alt") + the 1…9 chip.
    expect(within(row!).getByText("Alt")).toBeTruthy();
    expect(within(row!).getByText("1…9")).toBeTruthy();
  });

  it("shows the pinned-session shortcut without Alt in the Electron shell", () => {
    isNativeShell.mockReturnValue(true);
    renderWithQueryClient(<KeyboardShortcutsDialog />);
    toggleViaHotkey();
    const row = screen.getByText("Jump to a sidebar session (1–9)").closest("li");
    expect(row).toBeTruthy();
    expect(within(row!).queryByText("Alt")).toBeNull();
    expect(within(row!).getByText("1…9")).toBeTruthy();
  });

  it("lists Next and Previous session for Ctrl+Tab in Electron with quick_pick_palette on", () => {
    isNativeShell.mockReturnValue(true);
    isElectronShell.mockReturnValue(true);
    const { rerender } = renderWithQueryClient(<KeyboardShortcutsList />);
    expect(keysFor("Switch recent sessions")).toEqual(["Ctrl", "Tab"]);
    expect(screen.queryByText("Next session")).toBeNull();

    quickPickEnabled.mockReturnValue(true);
    rerender(<KeyboardShortcutsList />);
    expect(screen.queryByText("Switch recent sessions")).toBeNull();
    expect(keysFor("Next session")).toEqual(["Ctrl", "Tab"]);
    expect(keysFor("Previous session")).toEqual(["Ctrl", "⇧", "Tab"]);
  });

  it("shows the recent-session switcher and Back/Forward only in Electron", () => {
    const { rerender } = renderWithQueryClient(<KeyboardShortcutsList />);
    expect(screen.queryByText("Switch recent sessions")).toBeNull();

    isNativeShell.mockReturnValue(true);
    isElectronShell.mockReturnValue(true);
    rerender(<KeyboardShortcutsList />);
    expect(keysFor("Switch recent sessions")).toEqual(["Ctrl", "Tab"]);
    expect(keysFor("Go back")).toEqual(["Ctrl", "["]);
    expect(keysFor("Go forward")).toEqual(["Ctrl", "]"]);
    expect(
      screen.getByRole("heading", { name: "Navigation" }).closest("section")?.querySelector("li"),
    ).toHaveTextContent("Switch recent sessions");
  });

  it("lists ⌃` for a new shell", () => {
    renderWithQueryClient(<KeyboardShortcutsList />);
    expect(keysFor("Open a new shell")).toEqual(["Ctrl", "`"]);
  });

  it("lists the desktop menu commands only when the shell hands them to the page", () => {
    supportsBrowser.mockReturnValue(true);
    const { rerender } = renderWithQueryClient(<KeyboardShortcutsList />);
    expect(screen.queryByText("Close tab, or leave the session")).toBeNull();
    expect(screen.queryByText("Quit Omnigent")).toBeNull();
    expect(screen.queryByText("Reload the browser tab")).toBeNull();
    expect(screen.queryByText("Open a new browser tab")).toBeNull();
    expect(keysFor("Open Settings")).toEqual(["Ctrl", "Alt", ","]);

    supportsDesktopCommands.mockReturnValue(true);
    rerender(<KeyboardShortcutsList />);
    expect(keysFor("Open Settings")).toEqual(["Ctrl", ","]);
    expect(keysFor("Close tab, or leave the session")).toEqual(["Ctrl", "W"]);
    expect(keysFor("Close window")).toEqual(["Ctrl", "⇧", "W"]);
    expect(keysFor("Pin or unpin current session")).toEqual(["Ctrl", "Alt", "P"]);
    expect(keysFor("Archive current session")).toEqual(["Ctrl", "⇧", "A"]);
    expect(keysFor("Fork current session")).toEqual(["Ctrl", "Alt", "F"]);
    expect(keysFor("Quit Omnigent")).toEqual(["Ctrl", "Q"]);
    expect(keysFor("Open a new browser tab")).toEqual(["Ctrl", "T"]);
    expect(keysFor("Reload the browser tab")).toEqual(["Ctrl", "R"]);
    expect(keysFor("Focus the browser address bar")).toEqual(["Ctrl", "L"]);
    expect(keysFor("Show the next workspace tab")).toEqual(["Ctrl", "⇧", "]"]);
    expect(keysFor("Reopen the last closed tab")).toEqual(["Ctrl", "⇧", "T"]);
  });
});

describe("KeyboardShortcutsList question rows", () => {
  it("lists the question keys with the chat shortcuts on desktop", () => {
    renderWithQueryClient(<KeyboardShortcutsList />);

    expect(keysFor("Next question, or submit all answers")).toEqual(["↵"]);
    expect(keysFor("Pick a question option by number")).toEqual(["1…9"]);
  });

  it("hides the question keys in the mobile layout", () => {
    const matchMedia = window.matchMedia;
    vi.spyOn(window, "matchMedia").mockImplementation((query) => ({
      ...matchMedia(query),
      matches: query.includes("max-width"),
    }));
    renderWithQueryClient(<KeyboardShortcutsList />);

    expect(screen.queryByText("Next question, or submit all answers")).toBeNull();
    expect(screen.queryByText("Pick a question option by number")).toBeNull();
  });
});
