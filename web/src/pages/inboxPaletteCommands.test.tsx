import { act, cleanup, render } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { type PaletteCommand, usePaletteCommandsStore } from "@/store/paletteCommands";
import {
  chooseSettingValue,
  expectSetting,
  registeredPaletteCommands,
} from "@/test/paletteCommands";

import type { InboxEntry } from "./InboxPage";
import {
  INBOX_FILTER_SETTING_LABEL,
  InboxPaletteCommands,
  type InboxPaletteHandlers,
  type InboxPaletteState,
  inboxPaletteCommands,
  RESUME_SENDING_REASON,
} from "./inboxPaletteCommands";

const row = (id: string, title: string) => ({
  id,
  object: "conversation",
  title,
  created_at: 1,
  updated_at: 10,
  labels: {},
  permission_level: null,
});

// Only the fields the commands read; the page builds the full entries.
const approval = {
  kind: "approval",
  key: "approval:e1",
  at: 1,
  item: { row: row("s1", "Fix the parser") },
} as unknown as InboxEntry;
const fileComment = {
  kind: "comment",
  key: "comment:c1",
  at: 1,
  item: {
    row: row("s2", "Review docs"),
    comment: { id: "c1", path: "docs/a b.md", anchor_metadata: null },
  },
} as unknown as InboxEntry;
const automation = {
  kind: "automation",
  key: "automation:r1",
  at: 1,
  item: { runId: "r1", taskId: "t1", taskName: "Daily digest" },
} as unknown as InboxEntry;
const interrupted = {
  kind: "interrupted",
  key: "interrupted:s4",
  at: 1,
  item: { row: row("s4", "Migrate tables"), interruptedAt: 50 },
} as unknown as InboxEntry;
const suggestion = {
  kind: "suggestion",
  key: "suggestion:x",
  at: 1,
  item: {},
} as unknown as InboxEntry;

const TABS: InboxPaletteState["tabs"] = [
  { value: "all", label: "All" },
  { value: "awaiting", label: "Awaiting response" },
];

function state(overrides: Partial<InboxPaletteState> = {}): InboxPaletteState {
  return {
    filter: "all",
    tabs: TABS,
    entries: [interrupted, approval, fileComment, automation, suggestion],
    taskDetailsEnabled: true,
    resumeSending: () => false,
    ...overrides,
  };
}

function handlers(): InboxPaletteHandlers {
  return {
    chooseFilter: vi.fn(),
    navigate: vi.fn(),
    markAutomationRead: vi.fn(),
    dismissInterruptedRun: vi.fn(),
  };
}

const build = (overrides: Partial<InboxPaletteState> = {}, run = handlers()) => {
  const current = state(overrides);
  const commands = inboxPaletteCommands(current, { current: run }, { current: [] });
  return { commands, run };
};
const labels = (commands: readonly PaletteCommand[]) => commands.map(({ label }) => label);

describe("inboxPaletteCommands", () => {
  it("lists the filter, then each card's actions in the page's order, and none for suggestions", () => {
    expect(labels(build().commands)).toEqual([
      INBOX_FILTER_SETTING_LABEL,
      "Open interrupted “Migrate tables”",
      "Dismiss interrupted “Migrate tables”",
      "Open “Fix the parser” to respond",
      "Open file in “Review docs”",
      "Open automation “Daily digest”",
      "Mark failed “Daily digest” as read",
    ]);
  });

  it("offers the tabs the page shows, and picks one", async () => {
    const { commands, run } = build({
      tabs: [...TABS, { value: "advisor", label: "Omni Advisor" }],
      filter: "all",
    });
    const filter = expectSetting(commands, INBOX_FILTER_SETTING_LABEL, {
      current: "All",
      choices: ["All", "Awaiting response", "Omni Advisor"],
    });
    await chooseSettingValue(filter, "Awaiting response");
    expect(run.chooseFilter).toHaveBeenCalledWith("awaiting");
  });

  it("greys an interrupted card's Dismiss while its resume sends", () => {
    const { commands } = build({ resumeSending: ({ interruptedAt }) => interruptedAt === 50 });
    const find = (label: string) => commands.find((command) => command.label === label);
    expect(find("Dismiss interrupted “Migrate tables”")?.availability).toEqual({
      available: false,
      reason: RESUME_SENDING_REASON,
    });
    expect(find("Open interrupted “Migrate tables”")?.availability).toEqual({ available: true });
  });

  it("names a session comment's action Open, as its card does", () => {
    const sessionComment = {
      ...fileComment,
      item: {
        ...(fileComment as { item: object }).item,
        comment: { id: "c2", path: "x", anchor_metadata: {} },
      },
    } as unknown as InboxEntry;
    expect(labels(build({ entries: [sessionComment] }).commands)).toEqual([
      INBOX_FILTER_SETTING_LABEL,
      "Open “Review docs”",
    ]);
  });
});

describe("InboxPaletteCommands", () => {
  afterEach(() => {
    cleanup();
    usePaletteCommandsStore.setState({ groups: {} });
  });

  const mount = (props: InboxPaletteState & { handlers: InboxPaletteHandlers }, flag = true) => (
    <CapabilitiesProvider
      info={{ ...FALLBACK_SERVER_INFO, features: { quick_pick_palette: flag } }}
    >
      <InboxPaletteCommands {...props} />
    </CapabilitiesProvider>
  );
  const command = (label: string) =>
    registeredPaletteCommands().find((candidate) => candidate.label === label)!;

  it("runs each card's handlers: open links, the mark-reads and the interrupted dismiss", () => {
    const run = handlers();
    render(mount({ ...state(), handlers: run }));
    act(() => command("Open “Fix the parser” to respond").run());
    expect(run.navigate).toHaveBeenLastCalledWith("/c/s1");
    act(() => command("Open file in “Review docs”").run());
    expect(run.navigate).toHaveBeenLastCalledWith("/c/s2?file=docs%2Fa%20b.md&comment=c1");
    act(() => command("Mark failed “Daily digest” as read").run());
    expect(run.markAutomationRead).toHaveBeenCalledWith("r1");
    act(() => command("Open automation “Daily digest”").run());
    expect(run.navigate).toHaveBeenLastCalledWith("/tasks/t1");
    act(() => command("Open interrupted “Migrate tables”").run());
    expect(run.navigate).toHaveBeenLastCalledWith("/c/s4");
    expect(run.dismissInterruptedRun).not.toHaveBeenCalled();
    act(() => command("Dismiss interrupted “Migrate tables”").run());
    expect(run.dismissInterruptedRun).toHaveBeenCalledWith(
      expect.objectContaining({ interruptedAt: 50 }),
    );
  });

  it("keeps its rows across re-renders with the same cards, and runs the newest handlers", () => {
    const { rerender } = render(mount({ ...state(), handlers: handlers() }));
    const listed = command("Mark failed “Daily digest” as read");
    const latest = handlers();
    // The page rebuilds its entries each render; the same cards keep the same rows.
    rerender(mount({ ...state(), handlers: latest }));
    expect(command(listed.label)).toBe(listed);
    act(() => listed.run());
    expect(latest.markAutomationRead).toHaveBeenCalledOnce();
  });

  it("does nothing for a row accepted after its card left", () => {
    const run = handlers();
    const { rerender } = render(mount({ ...state(), handlers: run }));
    const listed = command("Mark failed “Daily digest” as read");
    rerender(mount({ ...state({ entries: [approval] }), handlers: run }));
    act(() => listed.run());
    expect(run.markAutomationRead).not.toHaveBeenCalled();
  });

  it("registers nothing with quick_pick_palette off", () => {
    render(mount({ ...state(), handlers: handlers() }, false));
    expect(registeredPaletteCommands()).toEqual([]);
  });
});
