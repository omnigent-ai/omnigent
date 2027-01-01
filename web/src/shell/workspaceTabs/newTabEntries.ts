// The new-tab page's rows: the workspace's apps, in a fixed order, built from the
// same commands as the "+" menu and ⌘K so labels, availability and shortcuts
// can't drift. Picking an app either shows a place in the tab (Files, a blank
// browser page, a side-chat draft), runs a command (starting a shell), or opens
// the workspace text search. Other shells can be found by search.

import { isCommandListed, type CommandAvailability } from "@/store/paletteCommands";
import type { ShortcutId } from "@/lib/shortcuts/registry";
import { WORKSPACE_TEXT_SEARCH_COPY } from "@/lib/workspaceTextSearchCopy";
import type { WorkspaceCommand, WorkspaceShellCommand } from "@/shell/workspaceCommands/model";
import type { DefaultWorkspaceTab } from "@/lib/workspaceTabPreferences";

import type { WorkspacePlace } from "./workspacePlace";

export type NewTabAppId =
  | "terminal"
  | "files"
  | "changes"
  | "pulls"
  | "agents"
  | "tasks"
  | "side-chat"
  | "browser"
  | "chrome-browser"
  | "search"
  | "space";

/** What picking a row does. */
export type NewTabAction =
  | { kind: "place"; place: WorkspacePlace }
  | { kind: "command"; command: WorkspaceCommand }
  /** Opens the workspace text search, as ⌘K and its shortcut do. */
  | { kind: "text-search" };

export interface NewTabEntry {
  id: NewTabAppId | `shell:${string}` | `space:${string}`;
  label: string;
  description?: string;
  keywords: readonly string[];
  shortcut?: ShortcutId;
  /** Set when the app can't open now; the row stays listed and says why. */
  disabledReason?: string;
  action: NewTabAction;
}

export interface NewTabFacts {
  /** The workspace's open commands (`workspaceOpenCommands`), as the "+" menu uses. */
  commands: readonly WorkspaceCommand[];
  /** Whether the workspace text search can open on this session; it explains there when it can't run. */
  textSearch: boolean;
  /** New space, where the viewer can build one, then the spaces the session can show. */
  spaces?: readonly NewTabSpace[];
}

/** A space row: New space without `id`, else a space the session can show. */
export interface NewTabSpace {
  id?: string;
  label: string;
  /** Muted text after the label, such as "Hidden". */
  detail?: string;
}

const PANEL_PLACES: Record<DefaultWorkspaceTab, { id: NewTabAppId; place: WorkspacePlace }> = {
  files: { id: "files", place: { kind: "files" } },
  changes: { id: "changes", place: { kind: "changes" } },
  github: { id: "pulls", place: { kind: "pulls" } },
  subagents: { id: "agents", place: { kind: "agents" } },
  tasks: { id: "tasks", place: { kind: "tasks" } },
};

/** The order apps are listed in, whatever order the commands arrive in; other shells follow Terminal. */
const ORDER: readonly NewTabAppId[] = [
  "terminal",
  "side-chat",
  "changes",
  "files",
  "pulls",
  "agents",
  "tasks",
  "browser",
  "chrome-browser",
  "space",
  "search",
];

function orderOf(entry: NewTabEntry): number {
  // Other shells sit just before Pull Requests, in the order they were declared.
  if (entry.id.startsWith("shell:")) return ORDER.indexOf("pulls") - 0.5;
  // The spaces follow New space, in the order the session lists them.
  if (entry.id.startsWith("space:")) return ORDER.indexOf("space");
  return ORDER.indexOf(entry.id as NewTabAppId);
}

function reasonOf(availability: CommandAvailability): string | undefined {
  return availability.available ? undefined : availability.reason;
}

/** Shell commands this workspace lists; hidden ones (no reason to show) are left out, as in ⌘K. */
function shellCommandsOf(commands: readonly WorkspaceCommand[]): WorkspaceShellCommand[] {
  return commands.filter(
    (command): command is WorkspaceShellCommand =>
      command.kind === "shell" && isCommandListed(command.availability),
  );
}

/**
 * The root page's rows. Shells appear only when the agent declares some, as in the
 * "+" menu; a hidden command (unavailable with no reason) isn't listed at all.
 */
export function newTabEntries({ commands, textSearch, spaces = [] }: NewTabFacts): NewTabEntry[] {
  const entries: NewTabEntry[] = [];
  const shells = shellCommandsOf(commands);
  const defaultShell = shells.find((command) => command.isDefault);
  if (defaultShell) {
    entries.push({
      id: "terminal",
      label: defaultShell.reconnecting ? "Terminal (reconnecting…)" : "Terminal",
      description: defaultShell.shell,
      keywords: defaultShell.keywords,
      // The new-shell chord, as the "+" menu and ⌘K show it.
      shortcut: defaultShell.shortcut,
      disabledReason: reasonOf(defaultShell.availability),
      action: { kind: "command", command: defaultShell },
    });
    for (const command of shells.filter((shell) => shell !== defaultShell)) {
      entries.push({ ...shellEntry(command), description: "Terminal" });
    }
  }
  for (const command of commands) {
    if (!isCommandListed(command.availability)) continue;
    switch (command.kind) {
      case "panel": {
        const { id, place } = PANEL_PLACES[command.tab];
        entries.push({
          id,
          label: command.menuLabel,
          keywords: command.keywords,
          disabledReason: reasonOf(command.availability),
          action: { kind: "place", place },
        });
        break;
      }
      case "browser":
        entries.push({
          id: "browser",
          label: "Browser",
          keywords: command.keywords,
          shortcut: command.shortcut,
          disabledReason: reasonOf(command.availability),
          action: { kind: "place", place: { kind: "web" } },
        });
        break;
      // Runs as ⌘K's does: the host opens the tab, and the New tab page gives way to it.
      case "chrome-browser":
        entries.push({
          id: "chrome-browser",
          label: command.menuLabel,
          keywords: command.keywords,
          disabledReason: reasonOf(command.availability),
          action: { kind: "command", command },
        });
        break;
      case "side-chat":
        entries.push({
          id: "side-chat",
          label: "Side chat",
          keywords: command.keywords,
          disabledReason: reasonOf(command.availability),
          action: { kind: "place", place: { kind: "chat" } },
        });
        break;
      default:
        break;
    }
  }
  for (const space of spaces) {
    entries.push(
      space.id === undefined
        ? {
            id: "space",
            label: space.label,
            keywords: ["space", "new space", "build", "app"],
            action: { kind: "place", place: { kind: "space" } },
          }
        : {
            id: `space:${space.id}`,
            label: space.label,
            ...(space.detail ? { description: space.detail } : {}),
            keywords: ["space", space.label],
            action: { kind: "place", place: { kind: "space", id: space.id } },
          },
    );
  }
  if (textSearch) {
    entries.push({
      id: "search",
      label: WORKSPACE_TEXT_SEARCH_COPY.app,
      keywords: ["search", "find", "grep", "content", "text", "find in files"],
      shortcut: "palette.text",
      action: { kind: "text-search" },
    });
  }
  // A stable sort keeps the shells in their declared order.
  return entries.sort((left, right) => orderOf(left) - orderOf(right));
}

/** A shell's own row, named as its "+" menu item is. */
function shellEntry(command: WorkspaceShellCommand): NewTabEntry {
  return {
    id: `shell:${command.shell}`,
    label: command.choiceLabel,
    keywords: command.keywords,
    shortcut: command.shortcut,
    disabledReason: reasonOf(command.availability),
    action: { kind: "command", command },
  };
}

/** Every listed shell, the default first. */
export function shellChoiceEntries(commands: readonly WorkspaceCommand[]): NewTabEntry[] {
  return shellCommandsOf(commands)
    .sort((left, right) => Number(right.isDefault) - Number(left.isDefault))
    .map(shellEntry);
}
