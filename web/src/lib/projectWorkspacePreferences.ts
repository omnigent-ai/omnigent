import { createStoredPreference } from "./storedChoicePreference";

function workspacePreference(hostId: string) {
  return createStoredPreference(
    `omnigent:last-project-workspace:${encodeURIComponent(hostId)}`,
    (stored) => stored || undefined,
    "",
  );
}

/** Last working directory used to create a folder project on this host. */
export function readLastProjectWorkspace(hostId: string): string | null {
  return workspacePreference(hostId).read() || null;
}

/** Remember only successful project creates; storage failures are non-fatal. */
export function writeLastProjectWorkspace(hostId: string, path: string): void {
  workspacePreference(hostId).write(path);
}
