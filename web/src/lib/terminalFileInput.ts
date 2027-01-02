// Files pasted or dropped on a terminal: which gestures are file gestures, and what the page
// tells the user about them. Text pastes never come here; they stay with the terminal engine.

import { attachmentFilename, clipboardFiles } from "./attachments";
import { TERMINAL_FILES_PER_GESTURE } from "./terminalFilesApi";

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
  const longestSpan = names.reduce(
    (longest, name) => Math.max(longest, name.split("\n").length),
    1,
  );
  // namesRest[k]: whether the text from boundary k on names files. Boundary 0 is the text's start
  // and boundary k the end of line ending k - 1; filled from the last boundary back, with no
  // recursion, so a paste of many short lines can't overflow the stack.
  const namesRest = new Array<boolean>(entryEnds.length + 1).fill(false);
  for (let boundary = entryEnds.length; boundary >= 0; boundary -= 1) {
    const position = boundary === 0 ? 0 : entryEnds[boundary - 1].end;
    if (position >= text.length) {
      namesRest[boundary] = true;
      continue;
    }
    const lastEnd = Math.min(entryEnds.length, boundary + longestSpan);
    for (let index = boundary; index < lastEnd; index += 1) {
      const entry = text.slice(position, entryEnds[index].start);
      if (namesRest[index + 1] && (entry.trim() === "" || entryNamesFile(entry, names))) {
        namesRest[boundary] = true;
        break;
      }
    }
  }
  return namesRest[0];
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

/** Why files pasted or dropped on a terminal weren't added to its input. */
export type TerminalFilesNoticeReason =
  /** The terminal can't take these files: a paste, or a session that isn't on this machine. */
  | "unsupported"
  | "read-only"
  /** A name holds a character no terminal input can carry safely. */
  | "unsafe-name"
  /** The drop's terminal reconnected, ended or changed while its paths were looked up. */
  | "abandoned"
  | "failed"
  /** A folder was dropped on a terminal on another computer; only its files could be sent. */
  | "folder"
  /** More files than one drop or paste may send. */
  | "too-many"
  /** Cancelled after some files had already reached the terminal's computer. */
  | "cancelled-after-send"
  /** Dropped before the desktop app knew whether the terminal's session runs on this computer. */
  | "not-ready";

/** What a paste or drop of `files` on a terminal says, as nothing is added to its input. */
export function terminalFilesNotice(
  files: readonly File[],
  reason: TerminalFilesNoticeReason,
): TerminalFilesNotice {
  const names = files.map(attachmentFilename);
  const several = names.length > 1;
  const label = terminalFileItemsLabel(names);
  const wasnt = several ? "weren't" : "wasn't";
  const it = several ? "them" : "it";
  switch (reason) {
    case "read-only":
      return {
        title: "This terminal is view-only",
        description: `You can't type in it, so ${label} ${wasnt} added.`,
      };
    case "unsafe-name":
      return {
        title: "This name can't be typed safely",
        description: `${label} ${wasnt} added because a name has characters a terminal can't take, such as control or invisible characters. Rename ${it}, or attach ${it} in the chat instead.`,
      };
    case "abandoned":
      return {
        title: "The drop stopped",
        description: `${label} ${wasnt} added because the terminal changed while ${several ? "they were" : "it was"} being added. Drop ${it} again.`,
      };
    case "failed":
      return {
        title: "Couldn't add the dropped items",
        description: `${label} ${wasnt} added. Try dropping ${it} again.`,
      };
    case "unsupported":
      return {
        title: "Files can't be added to a terminal yet",
        description: `${label} ${wasnt} added. Attach ${it} in the chat instead.`,
      };
    case "folder":
      return {
        title: "Folders can only be added to terminals on this computer",
        description: `${label} ${wasnt} added. Drop the files inside instead.`,
      };
    case "too-many":
      return {
        title: `Add up to ${TERMINAL_FILES_PER_GESTURE} files at a time`,
        description: `${label} ${wasnt} added.`,
      };
    case "cancelled-after-send":
      return {
        title: "Cancelled",
        description: `Nothing was typed. ${FILES_LEFT_NOTE}`,
      };
    case "not-ready":
      return {
        title: "The terminal isn't ready for drops yet",
        description: `${label} ${wasnt} added. Drop ${it} again in a moment.`,
      };
  }
}

const FILES_LEFT_NOTE =
  "Files already sent stay on the terminal's computer until the terminal closes.";

/** `notice`, saying files already sent stay on the terminal's computer when any did. */
export function withFilesLeftNote(notice: TerminalFilesNotice, sent: number): TerminalFilesNotice {
  if (sent <= 0) return notice;
  return { ...notice, description: `${notice.description} ${FILES_LEFT_NOTE}` };
}

/** What a send that the server or the terminal's computer refused says. */
export function terminalFilesRefusedNotice(
  files: readonly File[],
  message: string,
  sent = 0,
): TerminalFilesNotice {
  const names = files.map(attachmentFilename);
  const several = names.length > 1;
  return withFilesLeftNote(
    {
      title: "Couldn't add to the terminal",
      description: `${terminalFileItemsLabel(names)} ${several ? "weren't" : "wasn't"} added. ${message}`,
    },
    sent,
  );
}

/** The progress notice while files go to the terminal's computer. */
export function terminalFilesSendingNotice(
  files: readonly File[],
  progress: { index: number; count: number; sent: number; total: number },
): TerminalFilesNotice {
  const name = attachmentFilename(files[progress.index] ?? files[0]);
  const percent = progress.total > 0 ? Math.floor((progress.sent / progress.total) * 100) : 0;
  return {
    title: progress.count > 1 ? `Adding ${progress.index + 1} of ${progress.count}` : "Adding file",
    description: `Sending ${name} to the terminal's computer… ${percent}%`,
  };
}

/** The drop cue's label while a file drag is over a terminal that can't take it. */
export const TERMINAL_FILE_DROP_LABEL = "Files can't be added to a terminal yet";

/** The drop cue's label over a terminal on this machine, where a drop types the items' paths. */
export const TERMINAL_LOCAL_PATH_DROP_LABEL = "Drop to add the path";

/** The drop cue's label over a terminal on another computer, where files are sent and typed. */
export const TERMINAL_FILE_SEND_DROP_LABEL = "Drop to add the file";
