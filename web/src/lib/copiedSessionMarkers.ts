const STORAGE_KEY = "omnigent:copied-session-markers";
const MAX_MARKERS = 50;
let memory: string[] = [];
let storageFailed = false;

/** Session markers recently copied by the user, shared with other tabs when storage works. */
export function copiedSessionMarkers(): ReadonlySet<string> {
  if (!storageFailed) {
    try {
      const stored: unknown = JSON.parse(localStorage.getItem(STORAGE_KEY) ?? "[]");
      memory = Array.isArray(stored)
        ? stored
            .filter((marker): marker is string => typeof marker === "string")
            .slice(-MAX_MARKERS)
        : [];
    } catch {
      storageFailed = true;
    }
  }
  return new Set(memory);
}

/** Remember session markers actually copied by the user. */
export function rememberCopiedSessionMarkers(markers: readonly string[]): void {
  if (!markers.length) return;
  const previous = [...copiedSessionMarkers()].filter((marker) => !markers.includes(marker));
  memory = [...new Set([...previous, ...markers])].slice(-MAX_MARKERS);
  if (!storageFailed) {
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(memory));
    } catch {
      storageFailed = true;
    }
  }
}

/** Clear the in-memory state between tests; callers clear storage separately. */
export function resetCopiedSessionMarkersForTests(): void {
  memory = [];
  storageFailed = false;
}
