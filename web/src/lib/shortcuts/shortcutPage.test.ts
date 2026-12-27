import { isDeepStrictEqual } from "node:util";

import { describe, expect, it } from "vitest";

import { activeShortcutChords, SHORTCUT_GROUPS, shortcutBinding } from "./registry";
import {
  type ShortcutPageContext,
  type ShortcutPageGroup,
  type ShortcutPageRow,
  shortcutPageGroups,
} from "./shortcutPage";
import {
  GOLDEN_GROUP_FLAGS,
  GOLDEN_GROUPS,
  GOLDEN_ROWS,
  type GoldenRow,
} from "./shortcutPage.golden";

// Typed so that a new ShortcutPageContext field must be listed here.
const CONTEXT_FLAGS = Object.keys({
  native: true,
  electron: true,
  browser: true,
  submitWithModEnter: true,
  preventsKeyboardSubmit: true,
  alwaysSteer: true,
  quickPick: true,
  contentSearch: true,
  grids: true,
  splitTerminal: true,
  panesView: true,
  siblingSessions: true,
  desktopCommands: true,
} satisfies Record<keyof ShortcutPageContext, true>) as (keyof ShortcutPageContext)[];

/** Every combination of the context flags: 2^13 contexts. */
function everyContext(): ShortcutPageContext[] {
  return Array.from({ length: 1 << CONTEXT_FLAGS.length }, (_, bits) =>
    Object.fromEntries(CONTEXT_FLAGS.map((flag, index) => [flag, (bits & (1 << index)) !== 0])),
  ) as unknown as ShortcutPageContext[];
}

const pagesByPlatform = new Map<
  boolean,
  { context: ShortcutPageContext; groups: ShortcutPageGroup[] }[]
>();

/** Every context with the page it lists on this platform, built once for the whole file. */
function everyPage(mac: boolean) {
  let pages = pagesByPlatform.get(mac);
  if (!pages) {
    pages = everyContext().map((context) => ({
      context,
      groups: shortcutPageGroups(context, mac),
    }));
    pagesByPlatform.set(mac, pages);
  }
  return pages;
}

/** A page group as recorded, before rows named their registry binding. */
type RecordedGroup = Omit<ShortcutPageGroup, "items"> & {
  items: Omit<ShortcutPageRow, "shortcutId">[];
};

// The recorded rows predate the registry ids, which Settings search reads from the page.
function withoutShortcutIds(groups: ShortcutPageGroup[]): RecordedGroup[] {
  return groups.map((group) => ({
    ...group,
    items: group.items.map(({ shortcutId: _shortcutId, ...row }) => row),
  }));
}

/** The recorded groups for `context`, as the page would list them; adds unrecorded keys to `missingKeys`. */
function goldenGroupsFor(
  context: ShortcutPageContext,
  mac: boolean,
  missingKeys = new Set<string>(),
): RecordedGroup[] {
  const platform = mac ? 0 : 1;
  const caps = (keys: GoldenRow["keys"]) => keys[platform].split(" ");
  return Object.entries(GOLDEN_GROUP_FLAGS).flatMap(([title, flags]) => {
    const on = flags.filter((flag) => context[flag]);
    const key = `${title}: ${on.length > 0 ? on.join("+") : "-"}`;
    if (!(key in GOLDEN_GROUPS)) missingKeys.add(key);
    const group = GOLDEN_GROUPS[key];
    if (!group) return [];
    return [
      {
        title: group.title,
        ...("note" in group ? { note: group.note } : {}),
        items: group.rows.map((index) => {
          const row = GOLDEN_ROWS[index]!;
          return {
            label: row.label,
            keys: caps(row.keys),
            ...("alternateKeys" in row
              ? { alternateKeys: row.alternateKeys && caps(row.alternateKeys) }
              : {}),
            ...("desktopOnly" in row ? { desktopOnly: row.desktopOnly } : {}),
          };
        }),
      },
    ];
  });
}

describe("shortcutPageGroups against the recorded rows", () => {
  it.each([
    { platform: "macOS", mac: true },
    { platform: "other platforms", mac: false },
  ])("lists exactly the recorded rows in every context on $platform", ({ mac }) => {
    const pages = everyPage(mac);
    expect(pages).toHaveLength(8192);
    // One assertion per kind of failure: per-context expects dominate the run time.
    const missingKeys = new Set<string>();
    const differing = pages.flatMap(({ context, groups }) => {
      const listed = withoutShortcutIds(groups);
      const recorded = goldenGroupsFor(context, mac, missingKeys);
      return isDeepStrictEqual(listed, recorded) ? [] : [{ context, listed, recorded }];
    });
    expect([...missingKeys]).toEqual([]);
    const first = differing[0];
    if (first) {
      expect(first.listed, JSON.stringify(first.context)).toStrictEqual(first.recorded);
    }
    expect(differing.length).toBe(0);
  });
});

// A plain browser tab with no optional server features.
const BROWSER_TAB: ShortcutPageContext = {
  native: false,
  electron: false,
  browser: false,
  submitWithModEnter: false,
  preventsKeyboardSubmit: false,
  alwaysSteer: false,
  quickPick: false,
  contentSearch: false,
  grids: false,
  splitTerminal: false,
  panesView: false,
  siblingSessions: false,
  desktopCommands: false,
};

function labelsIn(context: ShortcutPageContext, title: string): string[] {
  const group = shortcutPageGroups(context).find((candidate) => candidate.title === title);
  return group?.items.map((item) => item.label) ?? [];
}

describe("shortcutPageGroups", () => {
  it("drops groups left with no rows", () => {
    expect(shortcutPageGroups(BROWSER_TAB).map((group) => group.title)).toEqual([
      "General",
      "In chats",
      "Navigation",
      "View",
      "Slash commands",
    ]);
    expect(
      shortcutPageGroups({ ...BROWSER_TAB, grids: true }).map((group) => group.title),
    ).toContain("Panes");
  });

  it("lists Next and Previous session instead of the recent switcher with quick_pick_palette on", () => {
    const desktop = { ...BROWSER_TAB, native: true, electron: true };
    expect(labelsIn(desktop, "Navigation")).toContain("Switch recent sessions");
    expect(labelsIn({ ...desktop, quickPick: true }, "Navigation")).toEqual(
      expect.arrayContaining(["Next session", "Previous session"]),
    );
    expect(labelsIn({ ...desktop, quickPick: true }, "Navigation")).not.toContain(
      "Switch recent sessions",
    );
    // A browser tab keeps Ctrl+Tab, so the page lists neither there.
    expect(labelsIn({ ...BROWSER_TAB, quickPick: true }, "Navigation")).not.toContain(
      "Next session",
    );
  });

  it("adds desktop menu rows only when the shell hands commands to the page", () => {
    const desktop = { ...BROWSER_TAB, native: true, electron: true, desktopCommands: true };
    expect(labelsIn(BROWSER_TAB, "General")).not.toContain("Quit Omnigent");
    expect(labelsIn(desktop, "General")).toContain("Quit Omnigent");
    expect(labelsIn(desktop, "View")).toContain("Reopen the last closed tab");
    expect(labelsIn(desktop, "View")).not.toContain("Reload the browser tab");
    expect(labelsIn({ ...desktop, browser: true }, "View")).toEqual(
      expect.arrayContaining(["Open a new browser tab", "Reload the browser tab"]),
    );
  });

  it("lists ⌘↵ sending but hides desktop-only rows where Enter inserts a newline", () => {
    const context = { ...BROWSER_TAB, preventsKeyboardSubmit: true };
    const touch = labelsIn(context, "In chats");
    // An attached keyboard's Mod+Enter sends there, so the page shows the ⌘↵ mapping.
    expect(touch.slice(0, 1)).toEqual(["Send message"]);
    expect(
      shortcutPageGroups(context)
        .find((group) => group.title === "In chats")
        ?.items.find((item) => item.label === "Send message")?.keys,
    ).toEqual(
      shortcutPageGroups({ ...BROWSER_TAB, submitWithModEnter: true })
        .find((group) => group.title === "In chats")
        ?.items.find((item) => item.label === "Send message")?.keys,
    );
    expect(touch).not.toContain("Pick a question option by number");
    expect(touch).toContain("Stop response");
    expect(labelsIn(BROWSER_TAB, "In chats").slice(0, 1)).toEqual(["Send message"]);
  });

  it("lists the archive chord wherever a browser tab with quick_pick_palette on acts on it", () => {
    for (const mac of [true, false]) {
      const bound = activeShortcutChords("session.archive", {
        mac,
        native: false,
        desktopMenu: false,
      });
      const listed = shortcutPageGroups({ ...BROWSER_TAB, quickPick: true }, mac)
        .flatMap((group) => group.items)
        .filter((row) => row.shortcutId === "session.archive");
      expect({ mac, listed: listed.length > 0 }).toEqual({ mac, listed: bound.length > 0 });
    }
  });

  it("widens the workspace tab digits when content search adds a tab", () => {
    const tabRow = (context: ShortcutPageContext) =>
      shortcutPageGroups(context)
        .find((group) => group.title === "View")
        ?.items.find((item) => item.label === "Select a workspace tab");
    expect(tabRow(BROWSER_TAB)?.keys).toContain("1…4");
    expect(tabRow({ ...BROWSER_TAB, contentSearch: true })?.keys).toContain("1…5");
    expect(labelsIn({ ...BROWSER_TAB, contentSearch: true }, "View")).toContain(
      "Search workspace contents",
    );
  });
});

describe("rows the registry binds", () => {
  it("are every row, each under its binding's group with its label here", () => {
    const titles = new Map(SHORTCUT_GROUPS.map((group) => [group.id, group.title]));
    // One assertion at the end: per-row expects across 8,192 contexts dominate the run time.
    const mismatches = new Set<string>();
    for (const { context, groups } of everyPage(true)) {
      for (const group of groups) {
        for (const row of group.items) {
          const binding = shortcutBinding(row.shortcutId);
          if (group.title !== titles.get(binding.group)) {
            mismatches.add(`${row.shortcutId} listed under ${group.title}`);
          }
          const label = binding.rowLabel?.(context) ?? binding.label;
          if (row.label !== label) mismatches.add(`${row.shortcutId} labelled ${row.label}`);
        }
      }
    }
    expect([...mismatches]).toEqual([]);
  });

  it("show the desktop menu's chord where the menu owns it, and the page's elsewhere", () => {
    const settingsKeys = (context: ShortcutPageContext) =>
      shortcutPageGroups(context, true)
        .flatMap((group) => group.items)
        .find((row) => row.shortcutId === "settings.open")?.keys;
    expect(settingsKeys({ ...BROWSER_TAB, desktopCommands: true })).toEqual(["⌘", ","]);
    expect(settingsKeys(BROWSER_TAB)).toEqual(["⌘", "⌥", ","]);
  });
});
