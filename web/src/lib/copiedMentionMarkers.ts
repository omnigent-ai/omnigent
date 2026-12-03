const STORAGE_KEY = "omnigent:copied-mention-markers";
const MAX_MARKERS = 50;
let memory: string[] = [];
let storageFailed = false;

/** Mention markers recently copied by the user, shared with other tabs when storage works. */
export function copiedMentionMarkers(): ReadonlySet<string> {
  if (!storageFailed) {
    let stored: string | null = null;
    try {
      stored = localStorage.getItem(STORAGE_KEY);
    } catch {
      storageFailed = true;
    }
    if (!storageFailed) {
      try {
        const parsed: unknown = JSON.parse(stored ?? "[]");
        memory = Array.isArray(parsed)
          ? parsed
              .filter((marker): marker is string => typeof marker === "string")
              .slice(-MAX_MARKERS)
          : [];
      } catch {
        memory = [];
      }
    }
  }
  return new Set(memory);
}

/** Remember mention markers actually copied by the user. */
export function rememberCopiedMentionMarkers(markers: readonly string[]): void {
  if (!markers.length) return;
  const previous = [...copiedMentionMarkers()].filter((marker) => !markers.includes(marker));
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
export function resetCopiedMentionMarkersForTests(): void {
  memory = [];
  storageFailed = false;
}
