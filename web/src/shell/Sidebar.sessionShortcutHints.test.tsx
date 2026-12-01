import { act, cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ALT_KEY, ARIA_MOD_KEY, MOD_KEY, SHIFT_KEY } from "@/components/KeyboardShortcut";
import { useConversations } from "@/hooks/useConversations";
import { COMMAND_HOLD_REVEAL_DELAY_MS, useCommandHoldStore } from "@/hooks/useCommandHold";
import { isMacPlatform } from "@/lib/hotkeys";
import { useLocation } from "react-router-dom";
import { PINNED_LABEL_KEY } from "@/lib/sessionListCache";
import { conversation as conv, conversationPage } from "@/test/sidebarMockHelpers";
import { renderSidebar } from "@/test/sidebarTestHelpers";
import { isCommandAvailable, type PaletteCommand } from "@/store/paletteCommands";

import { useSessionNavigationCommands } from "./sessionNavigationCommands";

vi.mock("@/hooks/useScopeCache", () => import("@/test/mockScopeCache"));
vi.mock("@/components/PermissionsModal", () => ({ PermissionsModal: () => null }));

const mocks = vi.hoisted(() => ({
  pinned: [] as ReturnType<typeof conv>[],
  mobile: false,
}));

vi.mock(import("@/hooks/useIsMobileViewport"), async (importOriginal) => ({
  ...(await importOriginal()),
  useIsMobileViewport: () => mocks.mobile,
}));

vi.mock("@/hooks/useConversations", async () => {
  const { conversationHooksMock } = await import("@/test/sidebarMockHelpers");
  return {
    ...conversationHooksMock(),
    usePinnedConversations: () => ({
      data: { conversations: mocks.pinned, filterHonored: true },
      isSuccess: true,
    }),
  };
});

const COMMAND_KEY = isMacPlatform() ? "Meta" : "Control";
const COMMAND_MODIFIER = isMacPlatform() ? { metaKey: true } : { ctrlKey: true };
const NINETEEN_PINNED_IDS = Array.from({ length: 19 }, (_, index) => `conv_${index + 1}`);

/** Pinned fixtures ordered by their pin label, so the first id gets slot 1. */
function pinnedFixtures(ids: string[]) {
  return ids.map((id, index) => conv(id, { labels: { [PINNED_LABEL_KEY]: String(1000 + index) } }));
}

/** Row ids in the order the sidebar renders them. */
function renderedRowIds(): string[] {
  return Array.from(
    document.querySelectorAll<HTMLElement>("li[data-sidebar-session-id]"),
    (row) => row.dataset.sidebarSessionId ?? "",
  );
}

function hints() {
  return document.querySelectorAll<HTMLElement>("[data-session-shortcut-hint]");
}

function rowOf(id: string): HTMLElement {
  const row = document.querySelector<HTMLElement>(`li[data-sidebar-session-id="${id}"]`);
  if (!row) throw new Error(`no sidebar row for ${id}`);
  return row;
}

/** The chip text of a row's hint, one entry per key cap. */
function hintKeys(row: HTMLElement): (string | null)[] {
  return Array.from(
    row.querySelectorAll('[data-session-shortcut-hint] [data-slot="kbd"]'),
    (keyCap) => keyCap.textContent,
  );
}

function pressCommand() {
  fireEvent.keyDown(window, { key: COMMAND_KEY, ...COMMAND_MODIFIER });
}

function releaseCommand() {
  fireEvent.keyUp(window, { key: COMMAND_KEY });
}

async function waitForHints(count: number) {
  await waitFor(() => expect(hints()).toHaveLength(count));
}

/** Waits past the reveal delay, so a held key would have shown its hints by now. */
async function waitPastRevealDelay() {
  await act(async () => {
    await new Promise((resolve) => {
      setTimeout(resolve, COMMAND_HOLD_REVEAL_DELAY_MS + 100);
    });
  });
}

beforeEach(() => {
  localStorage.clear();
  mocks.mobile = false;
  mocks.pinned = pinnedFixtures(["conv_a", "conv_b", "conv_c"]);
  vi.mocked(useConversations).mockImplementation(() =>
    conversationPage([conv("conv_x"), conv("conv_y")]),
  );
  useCommandHoldStore.setState({ held: false });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

let navigationCommands: PaletteCommand[] = [];
/** ⌘K's Next and Previous session as the palette reads them, and where they navigated. */
function SessionStepProbe() {
  navigationCommands = useSessionNavigationCommands();
  return <output data-testid="location">{useLocation().pathname}</output>;
}

/** Where the router is, for a chord that navigates. */
function LocationProbe() {
  return <output data-testid="location">{useLocation().pathname}</output>;
}

function navigationCommand(id: string): PaletteCommand {
  const command = navigationCommands.find((candidate) => candidate.id === id);
  if (!command) throw new Error(`no ${id} command`);
  return command;
}

describe("Sidebar session order for ⌘K", () => {
  it("lets Next and Previous session step through its rows with quick_pick_palette", async () => {
    renderSidebar({ features: { quick_pick_palette: true }, children: <SessionStepProbe /> });
    await waitFor(() =>
      expect(isCommandAvailable(navigationCommand("next-session").availability)).toBe(true),
    );
    const rows = renderedRowIds();
    // From no open session, Next enters at the top row and Previous then wraps to the bottom.
    act(() => navigationCommand("next-session").run());
    await waitFor(() => expect(screen.getByTestId("location")).toHaveTextContent(`/c/${rows[0]}`));
    act(() => navigationCommand("previous-session").run());
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(`/c/${rows.at(-1)}`),
    );
  });

  it("offers neither without quick_pick_palette", async () => {
    renderSidebar({ features: {}, children: <SessionStepProbe /> });
    await waitFor(() => expect(renderedRowIds()).toHaveLength(5));
    expect(isCommandAvailable(navigationCommand("next-session").availability)).toBe(false);
    expect(isCommandAvailable(navigationCommand("previous-session").availability)).toBe(false);
  });
});

describe("Sidebar numbered-row shortcut hints", () => {
  it("numbers the rows top to bottom only while the command key is held", async () => {
    renderSidebar();
    expect(hints()).toHaveLength(0);

    pressCommand();
    expect(hints()).toHaveLength(0); // still inside the reveal delay

    // Pinned rows come first, then the unpinned sessions below them.
    await waitForHints(5);
    const order = renderedRowIds();
    expect(order.slice(0, 3)).toEqual(["conv_a", "conv_b", "conv_c"]);
    order.forEach((id, index) => {
      expect(hintKeys(rowOf(id))).toEqual([MOD_KEY, ALT_KEY, String(index + 1)]);
    });

    releaseCommand();
    expect(hints()).toHaveLength(0);
  });

  it("shows the badge on a session that's still being created", async () => {
    mocks.pinned = [];
    vi.mocked(useConversations).mockImplementation(() =>
      conversationPage([conv("temp:new", { title: "New session draft", provisional: true })]),
    );
    renderSidebar();
    pressCommand();
    await waitForHints(1);
    const row = screen.getByRole("link", { name: /New session draft/ }).closest("li")!;
    expect(hintKeys(row)).toEqual([MOD_KEY, ALT_KEY, "1"]);
  });

  it("labels the desktop app's chord without Alt", async () => {
    vi.stubGlobal("omnigentDesktop", { kind: "electron" });
    renderSidebar();

    pressCommand();
    await waitForHints(5);
    expect(hintKeys(rowOf("conv_a"))).toEqual([MOD_KEY, "1"]);
    expect(hintKeys(rowOf(renderedRowIds()[3]!))).toEqual([MOD_KEY, "4"]);
  });

  it("labels the tenth to eighteenth rows with ⌘⌥⇧1–9 and gives no hint past them", async () => {
    mocks.pinned = pinnedFixtures(NINETEEN_PINNED_IDS);
    renderSidebar();

    pressCommand();
    await waitForHints(18);
    expect(hintKeys(rowOf("conv_9"))).toEqual([MOD_KEY, ALT_KEY, "9"]);
    expect(hintKeys(rowOf("conv_10"))).toEqual([MOD_KEY, ALT_KEY, SHIFT_KEY, "1"]);
    expect(hintKeys(rowOf("conv_18"))).toEqual([MOD_KEY, ALT_KEY, SHIFT_KEY, "9"]);
    expect(rowOf("conv_19").querySelector("[data-session-shortcut-hint]")).toBeNull();
    expect(rowOf("conv_x").querySelector("[data-session-shortcut-hint]")).toBeNull();
  });

  it("keeps the desktop app's hints while ⌥⇧ join the hold, then opens the tenth row", async () => {
    vi.stubGlobal("omnigentDesktop", { kind: "electron" });
    mocks.pinned = pinnedFixtures(NINETEEN_PINNED_IDS);
    renderSidebar({ children: <LocationProbe /> });

    pressCommand();
    await waitForHints(18);
    expect(hintKeys(rowOf("conv_1"))).toEqual([MOD_KEY, "1"]);
    expect(hintKeys(rowOf("conv_10"))).toEqual([MOD_KEY, ALT_KEY, SHIFT_KEY, "1"]);
    fireEvent.keyDown(window, { key: "Alt", ...COMMAND_MODIFIER, altKey: true });
    fireEvent.keyDown(window, { key: "Shift", ...COMMAND_MODIFIER, altKey: true, shiftKey: true });
    expect(hints()).toHaveLength(18);

    const secondNine = { ...COMMAND_MODIFIER, altKey: true, shiftKey: true };
    fireEvent.keyDown(window, { key: "!", code: "Digit1", ...secondNine });
    await waitFor(() => expect(screen.getByTestId("location")).toHaveTextContent("/c/conv_10"));
  });

  it("exposes the chord to assistive tech on numbered links", () => {
    mocks.pinned = pinnedFixtures(NINETEEN_PINNED_IDS);
    renderSidebar();

    expect(rowOf("conv_1").querySelector("a")).toHaveAttribute(
      "aria-keyshortcuts",
      `${ARIA_MOD_KEY}+Alt+1`,
    );
    expect(rowOf("conv_12").querySelector("a")).toHaveAttribute(
      "aria-keyshortcuts",
      `${ARIA_MOD_KEY}+Alt+Shift+3`,
    );
    expect(rowOf("conv_19").querySelector("a")).not.toHaveAttribute("aria-keyshortcuts");
  });

  it("hides the hints on window blur and when a digit is pressed", async () => {
    renderSidebar();
    pressCommand();
    await waitForHints(5);

    fireEvent.blur(window);
    expect(hints()).toHaveLength(0);

    pressCommand();
    await waitForHints(5);
    fireEvent.keyDown(window, { key: "1", ...COMMAND_MODIFIER });
    expect(hints()).toHaveLength(0);
  });

  it("skips a collapsed section, so the rows below it take its numbers", async () => {
    renderSidebar();
    fireEvent.click(screen.getByRole("button", { name: "Pinned" }));

    pressCommand();
    await waitForHints(2);
    const [first, second] = renderedRowIds().filter((id) => id === "conv_x" || id === "conv_y");
    expect(hintKeys(rowOf(first!))).toEqual([MOD_KEY, ALT_KEY, "1"]);
    expect(hintKeys(rowOf(second!))).toEqual([MOD_KEY, ALT_KEY, "2"]);
    releaseCommand();

    fireEvent.click(screen.getByRole("button", { name: "Pinned" }));
    pressCommand();
    await waitForHints(5);
    releaseCommand();
  });

  it("shows the New session chord while the command key is held, and while Shift joins", async () => {
    renderSidebar();
    const chord = screen
      .getByTestId("new-chat-button")
      .querySelector<HTMLElement>('[data-slot="shortcut-keys"]');
    expect(chord).not.toHaveClass("opacity-100");

    pressCommand();
    await waitFor(() => expect(chord).toHaveClass("opacity-100"));
    fireEvent.keyDown(window, { key: "Shift", ...COMMAND_MODIFIER, shiftKey: true });
    expect(hints()).toHaveLength(5);
    expect(chord).toHaveClass("opacity-100");
    releaseCommand();
    expect(chord).not.toHaveClass("opacity-100");
    expect(hints()).toHaveLength(0);
  });

  it("shows no hints on the mobile layout", async () => {
    mocks.mobile = true;
    renderSidebar();
    expect(rowOf("conv_a")).toBeTruthy();

    pressCommand();
    await waitPastRevealDelay();
    expect(useCommandHoldStore.getState().held).toBe(true);
    expect(hints()).toHaveLength(0);
    releaseCommand();
  });
});
