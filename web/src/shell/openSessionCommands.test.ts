import { describe, expect, it } from "vitest";

import { menuShortcutChords, type ShortcutId } from "@/lib/shortcuts/registry";
import { AVAILABLE, unavailableBecause } from "@/store/paletteCommands";

import {
  type OpenSessionCommandId,
  type OpenSessionFacts,
  openSessionCommands,
} from "./openSessionCommands";

const OWNER_FACTS: OpenSessionFacts = {
  canAddAgent: true,
  pinnable: true,
  factoryRoleCurrent: false,
  pinned: false,
  pinSaving: false,
  canShare: true,
  canFork: true,
  canMarkUnread: true,
  canCreateAutomation: true,
  archived: false,
  desktopShortcuts: false,
};

const ids = (facts: OpenSessionFacts) => openSessionCommands(facts).map((command) => command.id);

describe("openSessionCommands", () => {
  it("lists the header menu's actions in its order", () => {
    expect(openSessionCommands(OWNER_FACTS).map(({ id, label }) => [id, label])).toEqual([
      ["add-nested-agent", "Add nested agent"],
      ["pin", "Pin session"],
      ["share", "Share session"],
      ["fork", "Fork session"],
      ["export", "Export session"],
      ["rename", "Rename session"],
      ["mark-unread", "Mark session as unread"],
      ["create-automation", "Create automation from session"],
      ["archive", "Archive session"],
      ["delete", "Delete session"],
    ]);
  });

  it("leaves out what the menu hides", () => {
    expect(
      ids({
        ...OWNER_FACTS,
        canAddAgent: false,
        pinnable: false,
        canShare: false,
        canFork: false,
        canMarkUnread: false,
        canCreateAutomation: false,
      }),
    ).toEqual(["export", "rename", "archive", "delete"]);
  });

  it("offers the opposite toggle for a pinned or archived session", () => {
    const commands = openSessionCommands({ ...OWNER_FACTS, pinned: true, archived: true });
    expect(commands.map((command) => command.label)).toEqual(
      expect.arrayContaining(["Unpin session", "Unarchive session"]),
    );
    expect(commands.map((command) => command.id)).not.toContain("pin");
    expect(commands.map((command) => command.id)).not.toContain("archive");
  });

  it("keeps disabled actions listed with the reason they can't run", () => {
    const byId = new Map(
      openSessionCommands({
        ...OWNER_FACTS,
        pinSaving: true,
        shareDisabledReason: "Sharing is turned off on this server.",
        forkDisabledReason: "Forking this session isn't supported yet.",
      }).map((command) => [command.id, command.availability]),
    );
    expect(byId.get("pin")).toEqual(unavailableBecause("A pin change is still saving."));
    expect(byId.get("share")).toEqual(unavailableBecause("Sharing is turned off on this server."));
    expect(byId.get("fork")).toEqual(
      unavailableBecause("Forking this session isn't supported yet."),
    );
    expect(byId.get("rename")).toEqual(AVAILABLE);
  });

  it("shows the desktop menu bar's chords only where the desktop binds them", () => {
    const chords = (desktopShortcuts: boolean) =>
      openSessionCommands({ ...OWNER_FACTS, desktopShortcuts })
        .filter((command) => command.nativeShortcut)
        .map((command) => command.id);
    expect(chords(false)).toEqual([]);
    expect(chords(true)).toEqual(["pin", "fork", "archive"]);
  });

  it("shows the same chord as the desktop menu's registry binding for each command", () => {
    const bindings: Partial<Record<OpenSessionCommandId, ShortcutId>> = {
      pin: "session.pin",
      unpin: "session.pin",
      fork: "session.fork",
      archive: "session.archive",
      unarchive: "session.archive",
    };
    const desktopMenu = { mac: true, native: true, desktopMenu: true };
    const commands = [false, true].flatMap((toggled) =>
      openSessionCommands({
        ...OWNER_FACTS,
        pinned: toggled,
        archived: toggled,
        desktopShortcuts: true,
      }),
    );
    const withChords = commands.filter((command) => command.nativeShortcut);
    expect([...new Set(withChords.map((command) => command.id))].toSorted()).toEqual(
      Object.keys(bindings).toSorted(),
    );
    for (const command of withChords) {
      expect([command.nativeShortcut], command.id).toEqual(
        menuShortcutChords(bindings[command.id]!, desktopMenu),
      );
    }
  });

  it("marks only Delete as destructive", () => {
    expect(
      openSessionCommands(OWNER_FACTS)
        .filter((command) => command.destructive)
        .map((command) => command.id),
    ).toEqual(["delete"]);
  });
});
