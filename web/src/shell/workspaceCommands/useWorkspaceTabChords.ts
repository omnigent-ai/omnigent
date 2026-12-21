// New, Close and Reopen workspace tab: one action each for the chords and their
// ⌘K rows. Bound while the tab design is mounted, including with the sidebar
// closed, where New tab opens it and the others say why they wait.

import { useEffect, useMemo, useRef } from "react";
import { toast } from "sonner";

import { type DesktopCommandEvent, useDesktopCommand } from "@/lib/desktopCommands";
import { isMacPlatform } from "@/lib/hotkeys";
import type { Chord } from "@/lib/shortcuts/chord";
import { activeShortcutChords, matchesShortcut } from "@/lib/shortcuts/registry";
import { type PaletteCommand, usePaletteCommands } from "@/store/paletteCommands";

import type { WorkspaceTabActionCommand, WorkspaceTabListFacts } from "./model";
import { workspaceCommandIcon } from "./useWorkspacePaletteCommands";

export interface WorkspaceTabChordOptions {
  /** The routed session, which scopes the ⌘K rows; null offers nothing. */
  conversationId: string | null;
  /** The tab actions; only those with a chord are bound here. */
  commands: readonly WorkspaceTabActionCommand[];
  /** What the tab list looks like now, which says why a tab can't close. */
  facts: WorkspaceTabListFacts;
  /** Run an action; only called when it is available. */
  run: (command: WorkspaceTabActionCommand, origin?: WorkspaceTabRunOrigin) => void;
  /**
   * Whether the desktop app's Close (⌘W) is the sidebar's: focus is in it, or on a web page it
   * shows. Then Close closes the selected tab, as the Close tab chord does.
   */
  ownsDesktopClose?: (event: DesktopCommandEvent) => boolean;
}

/** Above the session's own Close, which leaves the session, and below a split pane's. */
const SIDEBAR_CLOSE_PRIORITY = 10;

/** Where a run came from, which a close hands on to its focus. */
export interface WorkspaceTabRunOrigin {
  /** Focus was in the sidebar, so it stays there on the tab selected next. */
  fromWorkspaceSidebar: boolean;
}

/** Registers the chorded tab actions' ⌘K rows and binds their chords. */
export function useWorkspaceTabChords(
  { conversationId, commands, facts, run, ownsDesktopClose }: WorkspaceTabChordOptions,
  isMac = isMacPlatform(),
): void {
  const runRef = useRef(run);
  runRef.current = run;
  const factsRef = useRef(facts);
  factsRef.current = facts;
  const ownsDesktopCloseRef = useRef(ownsDesktopClose);
  ownsDesktopCloseRef.current = ownsDesktopClose;
  const chorded = useMemo(
    () => (conversationId === null ? [] : commands.filter((command) => command.shortcut)),
    [conversationId, commands],
  );
  const chordedRef = useRef(chorded);
  chordedRef.current = chorded;
  // Rebuilt only when what the rows say changes, not on every render of the panel.
  const signature = JSON.stringify(
    chorded.map((command) => [command.id, command.label, command.availability]),
  );
  const paletteCommands = useMemo<PaletteCommand[]>(
    () =>
      chordedRef.current.map((command) => ({
        // The session is part of the id, so a row built for another session never runs.
        id: `workspace:${conversationId}:${command.id}`,
        label: command.label,
        icon: workspaceCommandIcon(command),
        keywords: [...command.keywords],
        availability: command.availability,
        // The sidebar's own chords aren't the app's, so they show as key caps only.
        nativeShortcut: command.shortcut
          ? (activeShortcutChords(command.shortcut, { mac: isMac })[0] as Chord | undefined)
          : undefined,
        // A close can open the unsaved-changes dialog, so it runs once the palette closed.
        movesFocus: true,
        run: () => runRef.current(command),
      })),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [signature, conversationId, isMac],
  );
  usePaletteCommands(`workspace-tabs:${conversationId ?? "none"}`, "Workspace", paletteCommands);

  const runChord = (command: WorkspaceTabActionCommand, origin?: WorkspaceTabRunOrigin) => {
    if (command.availability.available) runRef.current(command, origin);
    else if (command.action === "close-tab" && factsRef.current.selectedCloseRefusal) {
      toast.info(factsRef.current.selectedCloseRefusal);
    }
  };
  const runChordRef = useRef(runChord);
  runChordRef.current = runChord;
  useDesktopCommand(
    "close",
    ownsDesktopClose && conversationId !== null
      ? (event) => {
          if (!ownsDesktopCloseRef.current?.(event)) return false;
          const close = chordedRef.current.find((command) => command.action === "close-tab");
          if (!close) return false;
          // Focus stays in the sidebar, so the next Close closes the tab selected next.
          runChordRef.current(close, { fromWorkspaceSidebar: true });
          return true;
        }
      : null,
    { priority: SIDEBAR_CLOSE_PRIORITY },
  );

  useEffect(() => {
    const handler = (event: globalThis.KeyboardEvent): void => {
      const command = chordedRef.current.find(
        (candidate) =>
          candidate.shortcut !== undefined &&
          matchesShortcut(event, candidate.shortcut, { mac: isMac }),
      );
      if (!command) return;
      // The chord is the workspace's even when the action is unavailable.
      event.preventDefault();
      event.stopPropagation();
      if (event.repeat) return;
      runChordRef.current(command);
    };
    window.addEventListener("keydown", handler, true);
    return () => window.removeEventListener("keydown", handler, true);
  }, [isMac]);
}
