// Files pasted or dropped on a terminal: what the page tells the user while terminals can't
// take files yet. Text pastes never come here; they stay with the terminal engine.

import { attachmentFilename, clipboardFiles } from "./attachments";

export interface TerminalFilesNotice {
  title: string;
  description: string;
}

// A file URL in any letter case, and Windows drive-letter or UNC absolute paths.
const FILE_URL = /^file:\/\//i;
const WINDOWS_ABSOLUTE = /^(?:[A-Za-z]:[\\/]|\\\\)/;

/** Whether one line of a file copy's text is `name`, or an absolute path or file URL to it. */
function lineNamesFile(line: string, name: string): boolean {
  if (line === name) return true;
  let path = line;
  if (FILE_URL.test(path)) {
    try {
      path = decodeURIComponent(new URL(path).pathname);
    } catch {
      return false;
    }
  }
  if (path.startsWith("/")) return path.slice(path.lastIndexOf("/") + 1) === name;
  if (!WINDOWS_ABSOLUTE.test(path)) return false;
  return path.slice(Math.max(path.lastIndexOf("/"), path.lastIndexOf("\\")) + 1) === name;
}

// A file manager's copy names a few files; longer text is real content, and the check stays cheap.
const MAXIMUM_FILE_COPY_TEXT = 64 * 1024;

/** Whether `entry` names one of `names`: as written, or with the spaces around it trimmed. */
function entryNamesFile(entry: string, names: readonly string[]): boolean {
  const trimmed = entry.trim();
  return names.some((name) => lineNamesFile(entry, name) || lineNamesFile(trimmed, name));
}

/**
 * Whether `text` splits, at line endings, into entries that each name one of the files. A name
 * may itself hold line endings, so an entry may span as many lines as the longest name does.
 * Blank lines between entries are skipped.
 */
function textNamesFiles(text: string, names: readonly string[]): boolean {
  if (names.length === 0 || text.length > MAXIMUM_FILE_COPY_TEXT) return false;
  // Where an entry may end: before any line ending, or at the end of the text.
  const entryEnds = [...text.matchAll(/\r?\n/g)].map((match) => ({
    start: match.index,
    end: match.index + match[0].length,
  }));
  entryEnds.push({ start: text.length, end: text.length });
  const longestSpan = Math.max(...names.map((name) => name.split("\n").length));
  const settled = new Map<number, boolean>();
  const restNamesFiles = (position: number, firstEnd: number): boolean => {
    if (position >= text.length) return true;
    const known = settled.get(position);
    if (known !== undefined) return known;
    let found = false;
    const lastEnd = Math.min(entryEnds.length, firstEnd + longestSpan);
    for (let index = firstEnd; index < lastEnd && !found; index += 1) {
      const ending = entryEnds[index];
      const entry = text.slice(position, ending.start);
      found =
        (entry.trim() === "" || entryNamesFile(entry, names)) &&
        restNamesFiles(ending.end, index + 1);
    }
    settled.set(position, found);
    return found;
  };
  return restNamesFiles(0, 0);
}

/**
 * The files a paste carries when they are what was copied, else none. A file manager's copy
 * comes with only the files' names or paths as text; a spreadsheet's or a rich-text app's copy
 * carries real text beside an image, and that text belongs to the terminal.
 */
export function terminalPastedFiles(data: DataTransfer | null | undefined): File[] {
  const files = clipboardFiles(data);
  if (files.length === 0) return [];
  const text = data?.getData("text/plain") ?? "";
  const names = files.map((file) => file.name).filter(Boolean);
  return text.trim() === "" || textNamesFiles(text, names) ? files : [];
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
