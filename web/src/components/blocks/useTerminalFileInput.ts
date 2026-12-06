// Files pasted or dropped on a terminal pane are taken by the page before the terminal engine
// reads them as text, so a screenshot isn't lost and a file's bare name is never typed. Items
// dropped on a terminal whose session runs on this machine are typed as their own paths.

import { useCallback, useEffect, useRef } from "react";
import { toast } from "sonner";

import { useFileDropTarget } from "@/hooks/useFileDropTarget";
import {
  terminalFilesNotice,
  terminalPastedFiles,
  type TerminalFilesNoticeReason,
} from "@/lib/terminalFileInput";
import { askTerminalLocalPaths, type TerminalLocalPathsAnswer } from "@/lib/terminalLocalPaths";

/** The terminal a drop is bound to, captured when the drop lands. */
export interface TerminalDropTarget {
  /** The host the bound session runs on, as the page knew it at the drop. */
  sessionHostId: string;
  /** Whether the same terminal still takes input: same session, attach and host, connected. */
  isCurrent: () => boolean;
  /** Type `text` without Enter; `onResult` gets an error message, or null once typed. */
  type: (text: string, onResult: (error: string | null) => void) => void;
}

export interface TerminalFileInputOptions {
  /** The terminal's pane; null binds nothing, so pastes and drops behave as the engine has them. */
  pane: HTMLElement | null;
  /** Whether this terminal takes files at all; off leaves every gesture to the engine and browser. */
  enabled: boolean;
  /** Whether the terminal ignores typing, as for a viewer. */
  readOnly: boolean;
  /** One notice per terminal, so repeated gestures replace it instead of stacking. */
  noticeId: string;
  /** Whether this shell can answer dropped items' own paths. */
  localPathsAvailable?: boolean;
  /** The terminal a drop lands on, or null when it can't take typing now. */
  dropTarget?: () => TerminalDropTarget | null;
}

/**
 * Whether a drop's pane is still on screen and the keyboard is still where the drop left it, or
 * already in the pane. Otherwise typing would land in a hidden terminal, and pulling focus back
 * would send the user's next keystrokes after the path.
 */
function dropStillHere(pane: HTMLElement, focusAtDrop: Element | null): boolean {
  if (document.visibilityState !== "visible" || !pane.isConnected) return false;
  if (
    typeof pane.checkVisibility === "function" &&
    !pane.checkVisibility({ visibilityProperty: true, opacityProperty: true })
  ) {
    return false;
  }
  const focused = document.activeElement;
  return focused === focusAtDrop || (focused !== null && pane.contains(focused));
}

/** Take file pastes and drops on `pane`; returns whether a file drag is over it. */
export function useTerminalFileInput({
  pane,
  enabled,
  readOnly,
  noticeId,
  localPathsAvailable = false,
  dropTarget,
}: TerminalFileInputOptions): boolean {
  const target = enabled ? pane : null;
  const optionsRef = useRef({ readOnly, noticeId, localPathsAvailable, dropTarget });
  optionsRef.current = { readOnly, noticeId, localPathsAvailable, dropTarget };
  // Drops still waiting on the shell; ended when the terminal unmounts or stops taking files.
  const pendingRef = useRef(new Set<AbortController>());
  // Each drop settles after the one before it, so overlapping drops type in the order they landed.
  const lastDropRef = useRef<Promise<void>>(Promise.resolve());

  const notify = useCallback((files: readonly File[], reason: TerminalFilesNoticeReason) => {
    const notice = terminalFilesNotice(files, reason);
    toast.info(notice.title, { id: optionsRef.current.noticeId, description: notice.description });
  }, []);

  const takePastedFiles = useCallback(
    (files: readonly File[]) => {
      notify(files, optionsRef.current.readOnly ? "read-only" : "unsupported");
    },
    [notify],
  );

  const takeDroppedFiles = useCallback(
    (files: readonly File[], event: DragEvent) => {
      const options = optionsRef.current;
      const droppedOn = event.currentTarget instanceof HTMLElement ? event.currentTarget : null;
      const focusAtDrop = document.activeElement;
      if (options.readOnly) return notify(files, "read-only");
      // Bound now: a late answer can only reach the terminal the drop landed on.
      const bound = options.localPathsAvailable ? (options.dropTarget?.() ?? null) : null;
      if (bound === null || droppedOn === null) return notify(files, "unsupported");
      const controller = new AbortController();
      pendingRef.current.add(controller);
      const answered = askTerminalLocalPaths(files, {
        sessionHostId: bound.sessionHostId,
        signal: controller.signal,
      }).catch((): TerminalLocalPathsAnswer => ({ kind: "failed" }));
      const settled = lastDropRef.current
        .then(() => answered)
        .then((answer) => {
          if (controller.signal.aborted) return;
          if (!bound.isCurrent()) return notify(files, "abandoned");
          switch (answer.kind) {
            case "type":
              if (!dropStillHere(droppedOn, focusAtDrop)) return notify(files, "abandoned");
              bound.type(answer.input, (error) => {
                if (error !== null) notify(files, "failed");
              });
              return;
            case "unavailable":
              return notify(files, "unsupported");
            case "unsafe-name":
              return notify(files, "unsafe-name");
            case "abandoned":
              return notify(files, "abandoned");
            case "failed":
              return notify(files, "failed");
          }
        })
        // A later drop must not wait on one that threw.
        .catch(() => notify(files, "failed"))
        .finally(() => pendingRef.current.delete(controller));
      lastDropRef.current = settled;
    },
    [notify],
  );

  // The drop must not reach the chat composer that may sit behind an agent terminal.
  const isDragActive = useFileDropTarget(target, takeDroppedFiles, { exclusive: true });

  useEffect(() => {
    if (!target) return;
    // Capture phase: runs before the engine's own paste handler on its input element.
    const paste = (event: ClipboardEvent): void => {
      const files = terminalPastedFiles(event.clipboardData);
      if (files.length === 0) return;
      event.preventDefault();
      event.stopPropagation();
      takePastedFiles(files);
    };
    target.addEventListener("paste", paste, true);
    const pending = pendingRef.current;
    return () => {
      target.removeEventListener("paste", paste, true);
      for (const controller of pending) controller.abort();
      pending.clear();
    };
  }, [target, takePastedFiles]);

  return isDragActive;
}
