// Files pasted or dropped on a terminal pane are taken by the page before the terminal engine
// reads them as text, so a screenshot isn't lost and a file's bare name is never typed.

import { useCallback, useEffect, useRef } from "react";
import { toast } from "sonner";

import { useFileDropTarget } from "@/hooks/useFileDropTarget";
import { clipboardFiles } from "@/lib/attachments";
import { terminalFilesNotice } from "@/lib/terminalFileInput";

export interface TerminalFileInputOptions {
  /** The terminal's pane; null binds nothing, so pastes and drops behave as the engine has them. */
  pane: HTMLElement | null;
  /** Whether this terminal takes files at all; off leaves every gesture to the engine and browser. */
  enabled: boolean;
  /** Whether the terminal ignores typing, as for a viewer. */
  readOnly: boolean;
  /** One notice per terminal, so repeated gestures replace it instead of stacking. */
  noticeId: string;
}

/** Take file pastes and drops on `pane`; returns whether a file drag is over it. */
export function useTerminalFileInput({
  pane,
  enabled,
  readOnly,
  noticeId,
}: TerminalFileInputOptions): boolean {
  const target = enabled ? pane : null;
  const noticeRef = useRef({ readOnly, noticeId });
  noticeRef.current = { readOnly, noticeId };

  const takeFiles = useCallback((files: readonly File[]) => {
    const { readOnly: viewOnly, noticeId: id } = noticeRef.current;
    const notice = terminalFilesNotice(files, { readOnly: viewOnly });
    toast.info(notice.title, { id, description: notice.description });
  }, []);

  // The drop must not reach the chat composer that may sit behind an agent terminal.
  const isDragActive = useFileDropTarget(target, takeFiles, { exclusive: true });

  useEffect(() => {
    if (!target) return;
    // Capture phase: runs before the engine's own paste handler on its input element.
    const paste = (event: ClipboardEvent): void => {
      const files = clipboardFiles(event.clipboardData);
      if (files.length === 0) return;
      event.preventDefault();
      event.stopPropagation();
      takeFiles(files);
    };
    target.addEventListener("paste", paste, true);
    return () => target.removeEventListener("paste", paste, true);
  }, [target, takeFiles]);

  return isDragActive;
}
