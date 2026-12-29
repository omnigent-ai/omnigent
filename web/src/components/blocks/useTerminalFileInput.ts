// Files pasted or dropped on a terminal are taken before the engine reads them as text: items
// dropped on a terminal of this computer are typed as their own paths, and other files are
// sent to the terminal's computer and typed as their staged paths.

import { useCallback, useEffect, useRef } from "react";
import { toast } from "sonner";

import { useFileDropTarget } from "@/hooks/useFileDropTarget";
import {
  terminalFilesNotice,
  terminalFilesRefusedNotice,
  terminalFilesSendingNotice,
  terminalPastedFiles,
  withFilesLeftNote,
  type TerminalFilesNotice,
  type TerminalFilesNoticeReason,
} from "@/lib/terminalFileInput";
import { stageTerminalFiles, type TerminalFileSender } from "@/lib/terminalFileStaging";
import { askTerminalLocalPaths, type TerminalLocalPathsAnswer } from "@/lib/terminalLocalPaths";

/** The terminal a drop or paste is bound to, captured when it lands. */
export interface TerminalDropTarget {
  /** The host the bound session runs on, as the page knew it then, if it knew. */
  sessionHostId: string | null;
  /**
   * Whether that host is this computer, so dropped items can be typed as their own paths; null
   * while the desktop shell hasn't said which host this computer is.
   */
  hostIsThisMachine: boolean | null;
  /** Whether the same terminal still takes input: same session, attach and host, connected. */
  isCurrent: () => boolean;
  /** Type `text` without Enter; `onResult` gets an error message, or null once typed. */
  type: (text: string, onResult: (error: string | null) => void) => void;
  /** Send one file to the terminal's computer; absent where files can't be sent there. */
  send?: TerminalFileSender;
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
  /** Whether this shell can answer dropped items' own paths; null while it's still asked. */
  localPathsAvailable?: boolean | null;
  /** The terminal a gesture lands on, or null when it can't take typing now. */
  dropTarget?: () => TerminalDropTarget | null;
}

/** Where a gesture landed, and where the keyboard was then. */
interface GesturePlace {
  pane: HTMLElement;
  focus: Element | null;
}

/**
 * Whether a gesture's pane is still on screen and the keyboard is still where the gesture left
 * it, or already in the pane. Otherwise typing would land in a hidden terminal, and pulling focus
 * back would send the user's next keystrokes after the path.
 */
function stillHere({ pane, focus }: GesturePlace): boolean {
  if (document.visibilityState !== "visible" || !pane.isConnected) return false;
  if (
    typeof pane.checkVisibility === "function" &&
    !pane.checkVisibility({ visibilityProperty: true, opacityProperty: true })
  ) {
    return false;
  }
  const focused = document.activeElement;
  return focused === focus || (focused !== null && pane.contains(focused));
}

/** Whether a drop carries a folder, which only a terminal on this computer can take. */
function dropsFolder(event: DragEvent): boolean {
  return Array.from(event.dataTransfer?.items ?? []).some(
    (item) => item.kind === "file" && item.webkitGetAsEntry?.()?.isDirectory === true,
  );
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
  // Gestures still waiting on the shell or a send; ended when the terminal unmounts.
  const pendingRef = useRef(new Set<AbortController>());
  // Each gesture settles after the one before it, so overlapping ones type in landing order.
  const lastGestureRef = useRef<Promise<void>>(Promise.resolve());
  // Sends still to finish, so Cancel stops the queue, not only the file going now.
  const sendsRef = useRef(new Set<AbortController>());
  // Each send keeps its own notice, so a queued one can't replace an earlier one's result.
  const sendCountRef = useRef(0);

  const notify = useCallback((files: readonly File[], reason: TerminalFilesNoticeReason) => {
    const notice = terminalFilesNotice(files, reason);
    toast.info(notice.title, { id: optionsRef.current.noticeId, description: notice.description });
  }, []);

  /** A new gesture's controller; aborted when the terminal unmounts or stops taking files. */
  const begin = useCallback(() => {
    const controller = new AbortController();
    pendingRef.current.add(controller);
    return controller;
  }, []);

  /** Run `settle` after every earlier gesture has settled. */
  const inTurn = useCallback(
    (files: readonly File[], controller: AbortController, settle: () => Promise<void>) => {
      lastGestureRef.current = lastGestureRef.current
        .then(settle)
        // A later gesture must not wait on one that threw.
        .catch(() => notify(files, "failed"))
        .finally(() => pendingRef.current.delete(controller));
    },
    [notify],
  );

  /** Type `input` into the bound terminal, if it and the user's focus are still where they were. */
  const typeIfStillHere = useCallback(
    (files: readonly File[], bound: TerminalDropTarget, place: GesturePlace, input: string) => {
      if (!bound.isCurrent() || !stillHere(place)) return notify(files, "abandoned");
      bound.type(input, (error) => {
        if (error !== null) notify(files, "failed");
      });
    },
    [notify],
  );

  const typeLocalPaths = useCallback(
    (
      files: readonly File[],
      bound: TerminalDropTarget,
      sessionHostId: string,
      place: GesturePlace,
    ) => {
      const controller = begin();
      // Asked at once, so the stat runs while earlier gestures settle; typed in turn.
      const answered = askTerminalLocalPaths(files, {
        sessionHostId,
        signal: controller.signal,
      }).catch((): TerminalLocalPathsAnswer => ({ kind: "failed" }));
      inTurn(files, controller, async () => {
        const answer = await answered;
        if (controller.signal.aborted) return;
        if (!bound.isCurrent()) return notify(files, "abandoned");
        switch (answer.kind) {
          case "type":
            return typeIfStillHere(files, bound, place, answer.input);
          case "unavailable":
            return notify(files, "unsupported");
          case "unsafe-name":
          case "abandoned":
          case "failed":
            return notify(files, answer.kind);
        }
      });
    },
    [begin, inTurn, notify, typeIfStillHere],
  );

  const sendFiles = useCallback(
    (
      files: readonly File[],
      bound: TerminalDropTarget,
      send: TerminalFileSender,
      place: GesturePlace,
    ) => {
      sendCountRef.current += 1;
      const toastId = `${optionsRef.current.noticeId}:send:${sendCountRef.current}`;
      const say = (notice: TerminalFilesNotice): void => {
        toast.info(notice.title, { id: toastId, description: notice.description });
      };
      const controller = begin();
      const { signal } = controller;
      sendsRef.current.add(controller);
      const cancelAll = () => {
        for (const queued of sendsRef.current) queued.abort();
      };
      // Sent in turn too: the server takes one of a session's files at a time.
      inTurn(files, controller, async () => {
        const outcome = await stageTerminalFiles(files, {
          send,
          signal,
          // A gesture bound to a terminal that went away sends nothing more.
          isCurrent: () => bound.isCurrent(),
          onProgress: (progress) => {
            if (signal.aborted) return;
            const notice = terminalFilesSendingNotice(files, progress);
            toast.loading(notice.title, {
              id: toastId,
              description: notice.description,
              action: { label: "Cancel", onClick: cancelAll },
            });
          },
        }).finally(() => sendsRef.current.delete(controller));
        switch (outcome.kind) {
          case "type":
            toast.dismiss(toastId);
            if (signal.aborted) return;
            if (!bound.isCurrent() || !stillHere(place)) {
              return say(withFilesLeftNote(terminalFilesNotice(files, "abandoned"), files.length));
            }
            return typeIfStillHere(files, bound, place, outcome.input);
          case "cancelled":
            if (outcome.staged > 0) return say(terminalFilesNotice(files, "cancelled-after-send"));
            toast.dismiss(toastId);
            return;
          case "abandoned":
            return say(withFilesLeftNote(terminalFilesNotice(files, "abandoned"), outcome.staged));
          case "too-many":
            return say(terminalFilesNotice(files, "too-many"));
          case "unsafe-name":
            return say(
              withFilesLeftNote(terminalFilesNotice(files, "unsafe-name"), outcome.staged),
            );
          case "refused":
            return say(terminalFilesRefusedNotice(files, outcome.message, outcome.staged));
        }
      });
    },
    [begin, inTurn, typeIfStillHere],
  );

  const takePastedFiles = useCallback(
    (files: readonly File[], landedOn: HTMLElement) => {
      const options = optionsRef.current;
      const place = { pane: landedOn, focus: document.activeElement };
      if (options.readOnly) return notify(files, "read-only");
      const bound = options.dropTarget?.() ?? null;
      if (bound?.send === undefined) return notify(files, "unsupported");
      sendFiles(files, bound, bound.send, place);
    },
    [notify, sendFiles],
  );

  const takeDroppedFiles = useCallback(
    (files: readonly File[], event: DragEvent) => {
      const options = optionsRef.current;
      const landedOn = event.currentTarget instanceof HTMLElement ? event.currentTarget : null;
      const focus = document.activeElement;
      if (options.readOnly) return notify(files, "read-only");
      // Bound now: a late answer can only reach the terminal the drop landed on.
      const bound = options.dropTarget?.() ?? null;
      if (bound === null || landedOn === null) return notify(files, "unsupported");
      const place = { pane: landedOn, focus };
      // Not yet known whether the shell types paths: never send a copy of a local file.
      if (options.localPathsAvailable === null) return notify(files, "not-ready");
      if (options.localPathsAvailable) {
        // Not yet known whether this is a session here: never send a copy of a local file.
        if (bound.hostIsThisMachine === null) return notify(files, "not-ready");
        if (bound.hostIsThisMachine && bound.sessionHostId !== null) {
          return typeLocalPaths(files, bound, bound.sessionHostId, place);
        }
      }
      if (bound.send === undefined) return notify(files, "unsupported");
      if (dropsFolder(event)) return notify(files, "folder");
      sendFiles(files, bound, bound.send, place);
    },
    [notify, sendFiles, typeLocalPaths],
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
      takePastedFiles(files, target);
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
