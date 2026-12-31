// Send one file to the host of a session's terminal, where it's staged for the terminal to read.
// The server answers only the staged path; nothing is typed until the page types it.

import { attachmentFilename } from "./attachments";
import type { UploadProgressListener } from "./host";
import { authenticatedFetch } from "./identity";

/** At most this many files are sent for one drop or paste, one after another. */
export const TERMINAL_FILES_PER_GESTURE = 10;

/** How often a file waits for another one of the session's to finish before giving up. */
const BUSY_RETRIES = 5;
const BUSY_WAIT_MS = 1_000;

export type TerminalFileSent =
  | { ok: true; path: string }
  | {
      ok: false;
      /** The server's or runner's refusal code, `server_outdated`, or `failed`. */
      code: string;
      /** What to tell the user; already worded by the server where it gave one. */
      message: string;
      /** No answer says what happened: the host may have staged it if every byte went. */
      uncertain?: true;
    };

export interface TerminalFileGuard {
  signal?: AbortSignal;
  onUploadProgress?: UploadProgressListener;
}

const OUTDATED_SERVER = "Update the Omnigent server to add files to terminals.";
/** What a send that failed without a reason from the server says. */
export const TERMINAL_FILE_FAILED = "The file couldn't be added to the terminal.";
const FAILED = TERMINAL_FILE_FAILED;
const UNCERTAIN: TerminalFileSent = { ok: false, code: "failed", message: FAILED, uncertain: true };

function wait(ms: number, signal: AbortSignal | undefined): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(signal.reason ?? new DOMException("The operation was aborted.", "AbortError"));
      return;
    }
    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", stop);
      resolve();
    }, ms);
    const stop = () => {
      clearTimeout(timer);
      reject(signal?.reason ?? new DOMException("The operation was aborted.", "AbortError"));
    };
    signal?.addEventListener("abort", stop, { once: true });
  });
}

async function refusal(res: Response): Promise<TerminalFileSent> {
  let detail: unknown;
  try {
    detail = ((await res.json()) as { detail?: unknown }).detail;
  } catch {
    detail = undefined;
  }
  if (detail && typeof detail === "object") {
    const { code, message } = detail as { code?: unknown; message?: unknown };
    if (typeof code === "string") {
      return { ok: false, code, message: typeof message === "string" ? message : FAILED };
    }
  }
  // A server without the route answers a bare 404.
  if (res.status === 404) return { ok: false, code: "server_outdated", message: OUTDATED_SERVER };
  return UNCERTAIN;
}

/**
 * Send `file` to the host of `terminalId` and answer where it was staged. Rejects only when
 * `signal` aborts; every other failure is an answer.
 */
export async function sendTerminalFile(
  sessionId: string,
  terminalId: string,
  file: File,
  guard: TerminalFileGuard = {},
): Promise<TerminalFileSent> {
  const path =
    `/v1/sessions/${encodeURIComponent(sessionId)}` +
    `/resources/terminals/${encodeURIComponent(terminalId)}/files`;
  for (let attempt = 0; ; attempt += 1) {
    let res: Response;
    try {
      // eslint-disable-next-line no-await-in-loop -- one file at a time, retried in turn
      res = await authenticatedFetch(path, {
        method: "POST",
        body: file,
        headers: {
          "Content-Type": "application/octet-stream",
          "X-Omnigent-Filename": encodeURIComponent(attachmentFilename(file)),
        },
        signal: guard.signal,
        onUploadProgress: guard.onUploadProgress,
        // A busy 429 is retried below, on its own clock.
        retryRateLimited: false,
      });
    } catch (error) {
      if (guard.signal?.aborted) throw error;
      // The bytes may have gone and only the answer been lost.
      return UNCERTAIN;
    }
    if (res.ok) {
      let staged: unknown;
      try {
        // eslint-disable-next-line no-await-in-loop -- the answer of this one attempt
        staged = ((await res.json()) as { path?: unknown }).path;
      } catch {
        staged = undefined;
      }
      return typeof staged === "string" && staged.startsWith("/")
        ? { ok: true, path: staged }
        : UNCERTAIN;
    }
    if (res.status !== 429 || attempt >= BUSY_RETRIES) return refusal(res);
    // The server took none of this attempt's bytes; the resend reports from zero.
    guard.onUploadProgress?.(0, null);
    // eslint-disable-next-line no-await-in-loop -- another of the session's files is in flight
    await wait(BUSY_WAIT_MS, guard.signal);
  }
}
