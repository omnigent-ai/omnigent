import { randomUUID } from "@/lib/randomUUID";

import {
  cancelWorkspaceRequest,
  getDesktopFeatures,
  hasCancelWorkspaceRequestBridge,
  hasWorkspaceFastTrackBridge,
  workspaceFastTrackRequest,
} from "@/lib/nativeBridge";

/**
 * The local file fast track: in the desktop app, the shell's workspace helper
 * answers some of a session's requests itself instead of a round trip through
 * the server and runner. The page sends only the URL: the shell asks the server
 * what the session may read.
 */

/** A shell capability: the page may cancel a request it named with a `requestId`. */
const CANCEL_REQUESTS_CAPABILITY = "cancel_requests";
/** A shell capability: it reports a session's branch, push target and remotes. */
const REPOSITORY_CONTEXT_CAPABILITY = "repository_context";

let shellFastTrack: Promise<readonly string[]> | null = null;

/** What this shell's fast track can do; nothing where it has none. */
function shellFastTrackCapabilities(): Promise<readonly string[]> {
  if (!hasWorkspaceFastTrackBridge()) return Promise.resolve([]);
  shellFastTrack ??= getDesktopFeatures().then((features) => {
    const listed = features?.workspaceFastTrackCapabilities;
    // The first fast-track shells list no capabilities.
    return features?.workspaceFastTrack === true && Array.isArray(listed) ? listed : [];
  });
  return shellFastTrack;
}

/** Whether this shell reports a session's repository context; older shells and Intel Macs don't. */
export async function shellServesRepositoryContext(): Promise<boolean> {
  return (await shellFastTrackCapabilities()).includes(REPOSITORY_CONTEXT_CAPABILITY);
}

/** Whether this shell cancels requests by ID: it lists the capability and has the method. */
async function shellCancelsRequests(): Promise<boolean> {
  if (!hasCancelWorkspaceRequestBridge()) return false;
  return (await shellFastTrackCapabilities()).includes(CANCEL_REQUESTS_CAPABILITY);
}

function abortError(signal: AbortSignal): unknown {
  return signal.reason ?? new DOMException("The operation was aborted.", "AbortError");
}

/**
 * Sends one request to the shell. With a signal it rejects as soon as the
 * signal aborts, and a shell that can cancel is told to stop the request.
 */
export async function askShell(
  request: Parameters<typeof workspaceFastTrackRequest>[0],
  signal: AbortSignal | null | undefined,
): Promise<Awaited<ReturnType<typeof workspaceFastTrackRequest>>> {
  if (!signal) return workspaceFastTrackRequest(request);
  if (signal.aborted) throw abortError(signal);
  // One ID per physical request, so a cancel can't reach another one.
  const requestId = (await shellCancelsRequests()) ? randomUUID() : undefined;
  if (signal.aborted) throw abortError(signal);
  let onAbort: (() => void) | undefined;
  const aborted = new Promise<never>((_, reject) => {
    onAbort = () => {
      if (requestId) cancelWorkspaceRequest(requestId);
      reject(abortError(signal));
    };
    signal.addEventListener("abort", onAbort, { once: true });
  });
  try {
    return await Promise.race([
      workspaceFastTrackRequest(requestId ? { ...request, requestId } : request),
      aborted,
    ]);
  } finally {
    signal.removeEventListener("abort", onAbort!);
  }
}

/** Forgets cached state; for tests. */
export function resetWorkspaceFastTrackForTests(): void {
  shellFastTrack = null;
}
