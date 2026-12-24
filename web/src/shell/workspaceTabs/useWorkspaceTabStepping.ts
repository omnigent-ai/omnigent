// Previous / Next Sidebar Tab (⇧⌘[ / ⇧⌘]) in the workspace sidebar. The page steps on the chord
// and keeps it from the Go menu; the menu gets the keys the page didn't handle, such as from a
// browser page with focus. A code editor keeps them where these keys are folding shortcuts.
import { useEffect, useRef } from "react";

import { useDesktopCommand } from "@/lib/desktopCommands";
import { TAB_KEY_OWNING_DIALOG_OR_MENU } from "@/lib/hotkeys";
import { matchesShortcut } from "@/lib/shortcuts/registry";

/** Monaco and the CodeMirror file editor both bind the fold keys. */
const FOLDING_EDITORS = ".monaco-editor, .cm-editor";

/**
 * The entry one step from `current` in `direction`, wrapping at both ends. With nothing
 * selected, the first entry going forward and the last going back.
 */
export function adjacentStripEntry<Id>(
  entryIds: readonly Id[],
  current: Id | null,
  direction: -1 | 1,
): Id | null {
  if (entryIds.length === 0) return null;
  const index = current === null ? -1 : entryIds.indexOf(current);
  if (index === -1) return entryIds[direction === 1 ? 0 : entryIds.length - 1]!;
  return entryIds[(index + direction + entryIds.length) % entryIds.length]!;
}

/**
 * Run `onStep` for Previous / Next Sidebar Tab: from the chord, which the page then keeps from
 * the desktop menu, or from the menu for a key the page didn't handle.
 */
export function useWorkspaceTabStepChords(onStep: ((direction: -1 | 1) => void) | null): void {
  const latest = useRef(onStep);
  latest.current = onStep;
  const enabled = onStep !== null;
  useDesktopCommand("previous-tab", enabled ? () => latest.current?.(-1) : null);
  useDesktopCommand("next-tab", enabled ? () => latest.current?.(1) : null);
  useEffect(() => {
    if (!enabled) return;
    const handler = (event: KeyboardEvent) => {
      const direction = matchesShortcut(event, "workspace.previousTab")
        ? -1
        : matchesShortcut(event, "workspace.nextTab")
          ? 1
          : 0;
      if (direction === 0) return;
      const active = document.activeElement;
      if (active?.closest(FOLDING_EDITORS) || active?.closest(TAB_KEY_OWNING_DIALOG_OR_MENU)) {
        return;
      }
      // A handled key never reaches the shell's menu, so a press steps once.
      event.preventDefault();
      event.stopPropagation();
      latest.current?.(direction);
    };
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  }, [enabled]);
}

/** The strip's button for `tabId`, which carries it as `data-workspace-tab-id`. */
function stripTabButton(tabId: string): HTMLElement | undefined {
  return [...document.querySelectorAll<HTMLElement>("[data-workspace-tab-id]")].find(
    (element) => element.dataset.workspaceTabId === tabId,
  );
}

/** The tabs sidebar: step its strip's entries in order, wrapping, focusing the tab. */
export function useWorkspaceTabStepping({
  entryIds,
  selectedId,
  onSelect,
  enabled,
}: {
  /** The strip's entries in order. */
  entryIds: readonly string[];
  /** The entry the strip shows as selected, if any. */
  selectedId: string | null;
  onSelect: (tabId: string) => boolean | void;
  enabled: boolean;
}): void {
  const step = (direction: -1 | 1) => {
    let current = selectedId;
    for (let index = 0; index < entryIds.length; index += 1) {
      const next = adjacentStripEntry(entryIds, current, direction);
      if (next === null || (next === selectedId && index > 0)) return;
      if (onSelect(next) !== false) {
        requestAnimationFrame(() => stripTabButton(next)?.focus());
        return;
      }
      current = next;
    }
  };
  const active = enabled && entryIds.length > 0;
  useWorkspaceTabStepChords(active ? step : null);
}
