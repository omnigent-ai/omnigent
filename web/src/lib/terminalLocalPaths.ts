// Items dropped on a terminal whose session runs on this machine are typed as their own paths,
// as a native terminal does: nothing is uploaded or copied. The desktop shell answers the paths;
// the page only types them, as escaped shell words, into the terminal the drop was bound to.

import {
  cancelTerminalLocalPaths,
  getDesktopFeatures,
  hasTerminalLocalPathsBridge,
  terminalLocalPaths,
} from "./nativeBridge";
import { randomUUID } from "./randomUUID";
import { terminalPathsInput } from "./terminalPathWord";

/** What a drop does with the shell's answer. */
export type TerminalLocalPathsAnswer =
  | { kind: "type"; input: string }
  /** Not this machine's session, or the shell can't answer: keep today's notice. */
  | { kind: "unavailable" }
  /** A name holds a character no terminal input can carry safely. */
  | { kind: "unsafe-name" }
  /** The drop's terminal, page or server changed meanwhile, or it was cancelled. */
  | { kind: "abandoned" }
  | { kind: "failed" };

// The drop isn't this machine's to answer: the session is elsewhere, or the shell can't.
const UNAVAILABLE = new Set([
  "not_local",
  "no_path",
  "missing_handler",
  "unsupported_platform",
  "unavailable",
]);
const ABANDONED = new Set(["changed", "cancelled"]);

let available: Promise<boolean> | null = null;

/** Whether this shell answers dropped items' own paths: both bridge methods and the feature. */
export function terminalLocalPathsAvailable(): Promise<boolean> {
  if (!hasTerminalLocalPathsBridge()) return Promise.resolve(false);
  available ??= getDesktopFeatures().then((features) => {
    const version = features?.terminalLocalPaths?.version;
    return typeof version === "number" && version >= 1;
  });
  return available;
}

/** Forgets the shell's answer; for tests. */
export function resetTerminalLocalPathsForTests(): void {
  available = null;
}

/**
 * Ask the shell for `files`' own paths on `sessionHostId`, in drop order, and turn them into the
 * terminal input to type. Aborting `signal` cancels the shell's request.
 */
export async function askTerminalLocalPaths(
  files: readonly File[],
  { sessionHostId, signal }: { sessionHostId: string; signal: AbortSignal },
): Promise<TerminalLocalPathsAnswer> {
  if (signal.aborted) return { kind: "abandoned" };
  const requestId = randomUUID().replace(/[^A-Za-z0-9_-]/g, "");
  const cancel = () => cancelTerminalLocalPaths(requestId);
  signal.addEventListener("abort", cancel, { once: true });
  let outcome;
  try {
    outcome = await terminalLocalPaths({ requestId, sessionHostId, files: [...files] });
  } finally {
    signal.removeEventListener("abort", cancel);
  }
  if (signal.aborted) return { kind: "abandoned" };
  if (outcome.ok) {
    const input = terminalPathsInput(outcome.paths);
    return input === null ? { kind: "unsafe-name" } : { kind: "type", input };
  }
  if (UNAVAILABLE.has(outcome.refused)) return { kind: "unavailable" };
  if (ABANDONED.has(outcome.refused)) return { kind: "abandoned" };
  return { kind: "failed" };
}
