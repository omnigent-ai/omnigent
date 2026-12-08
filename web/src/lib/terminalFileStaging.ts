// One drop or paste of files on a terminal whose session runs on another computer: each file is
// sent there in turn, and the staged paths become one line of shell words to type.

import {
  TERMINAL_FILE_FAILED,
  TERMINAL_FILES_PER_GESTURE,
  type TerminalFileSent,
} from "./terminalFilesApi";
import { terminalPathsInput } from "./terminalPathWord";

/** Sends one file; see `sendTerminalFile`. */
export type TerminalFileSender = (
  file: File,
  guard: { signal: AbortSignal; onUploadProgress: (loaded: number, total: number | null) => void },
) => Promise<TerminalFileSent>;

/** How far a gesture's files have gone: the file being sent, and how much of all of them. */
export interface TerminalFilesProgress {
  /** Zero-based index of the file being sent. */
  index: number;
  count: number;
  /** Bytes sent across the gesture's files, and their total. */
  sent: number;
  total: number;
}

export type TerminalFilesOutcome =
  /** Every file is staged; type `input`. */
  | { kind: "type"; input: string }
  | { kind: "too-many" }
  /** A staged path can't be typed as a shell word; `staged` files are on the host. */
  | { kind: "unsafe-name"; staged: number }
  /** The server or runner refused one file; nothing is typed. */
  | { kind: "refused"; code: string; message: string; staged: number }
  /** Stopped by the signal; `staged` files had reached the host, or had been sent in full. */
  | { kind: "cancelled"; staged: number }
  /** The terminal the gesture was bound to went away before a file was sent. */
  | { kind: "abandoned"; staged: number };

/** Send `files` one at a time and answer what to type, or why nothing is typed. */
export async function stageTerminalFiles(
  files: readonly File[],
  {
    send,
    signal,
    isCurrent = () => true,
    onProgress,
  }: {
    send: TerminalFileSender;
    signal: AbortSignal;
    /** Whether the terminal is still the one the gesture was bound to; asked before each file. */
    isCurrent?: () => boolean;
    onProgress?: (progress: TerminalFilesProgress) => void;
  },
): Promise<TerminalFilesOutcome> {
  if (files.length > TERMINAL_FILES_PER_GESTURE) return { kind: "too-many" };
  const total = files.reduce((sum, file) => sum + file.size, 0);
  const paths: string[] = [];
  let before = 0;
  for (const [index, file] of files.entries()) {
    if (signal.aborted) return { kind: "cancelled", staged: paths.length };
    if (!isCurrent()) return { kind: "abandoned", staged: paths.length };
    onProgress?.({ index, count: files.length, sent: before, total });
    // Once every byte is out, the host may stage the file even if its answer never comes back.
    let sentInFull = false;
    let answer: TerminalFileSent;
    try {
      // eslint-disable-next-line no-await-in-loop -- one file in flight per session
      answer = await send(file, {
        signal,
        onUploadProgress: (loaded, length) => {
          // A resend after a busy answer reports from zero again.
          sentInFull = length !== null && loaded >= length;
          onProgress?.({ index, count: files.length, sent: before + loaded, total });
        },
      });
    } catch {
      if (!signal.aborted) {
        return {
          kind: "refused",
          code: "failed",
          message: TERMINAL_FILE_FAILED,
          staged: paths.length + (sentInFull ? 1 : 0),
        };
      }
      return { kind: "cancelled", staged: paths.length + (sentInFull ? 1 : 0) };
    }
    if (signal.aborted) {
      return { kind: "cancelled", staged: paths.length + (answer.ok || sentInFull ? 1 : 0) };
    }
    if (!answer.ok) {
      // A failure with no answer after every byte went may still have left the file there.
      const maybeThere = answer.uncertain === true && sentInFull ? 1 : 0;
      return {
        kind: "refused",
        code: answer.code,
        message: answer.message,
        staged: paths.length + maybeThere,
      };
    }
    paths.push(answer.path);
    before += file.size;
  }
  const input = terminalPathsInput(paths);
  return input === null ? { kind: "unsafe-name", staged: paths.length } : { kind: "type", input };
}
