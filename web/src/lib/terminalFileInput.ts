// Files pasted or dropped on a terminal: what the page tells the user while terminals can't
// take files yet. Text pastes never come here; they stay with the terminal engine.

import { attachmentFilename } from "./attachments";

export interface TerminalFilesNotice {
  title: string;
  description: string;
}

/** The items a notice names: "a.png", "a.png and b.png", "a.png and 2 more". */
export function terminalFileItemsLabel(names: readonly string[]): string {
  const [first = "", second] = names;
  if (names.length <= 1) return first;
  if (names.length === 2) return `${first} and ${second}`;
  return `${first} and ${names.length - 1} more`;
}

/** What a paste or drop of `files` on a terminal says, as nothing is added to its input. */
export function terminalFilesNotice(
  files: readonly File[],
  { readOnly }: { readOnly: boolean },
): TerminalFilesNotice {
  const names = files.map(attachmentFilename);
  const label = terminalFileItemsLabel(names);
  const wasnt = names.length > 1 ? "weren't" : "wasn't";
  if (readOnly) {
    return {
      title: "This terminal is view-only",
      description: `You can't type in it, so ${label} ${wasnt} added.`,
    };
  }
  return {
    title: "Files can't be added to a terminal yet",
    description: `${label} ${wasnt} added. Attach ${names.length > 1 ? "them" : "it"} in the chat instead.`,
  };
}

/** The drop cue's label while a file drag is over a terminal. */
export const TERMINAL_FILE_DROP_LABEL = "Files can't be added to a terminal yet";
