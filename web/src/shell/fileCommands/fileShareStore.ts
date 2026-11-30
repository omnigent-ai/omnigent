// The file the Share dialog is open for, asked for by the Share file action on any surface.

import { create } from "zustand";

export interface FileShareTarget {
  conversationId: string;
  /** Its path from the workspace root, which the share link opens full screen. */
  relativePath: string;
}

interface FileShareState {
  target: FileShareTarget | null;
  open: boolean;
}

export const useFileShareStore = create<FileShareState>(() => ({ target: null, open: false }));

/** Open the Share dialog for `target`. */
export function openFileShare(target: FileShareTarget): void {
  useFileShareStore.setState({ target, open: true });
}

/** Close the dialog; the target stays until the next one, so it closes without changing. */
export function setFileShareOpen(open: boolean): void {
  useFileShareStore.setState({ open });
}
