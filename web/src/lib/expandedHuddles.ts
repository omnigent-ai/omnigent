// Which huddles show their agents' sessions in the sidebar. A huddle's agents
// are folded away by default, so only the ones the user opened are kept.

import { useSyncExternalStore } from "react";

const STORAGE_KEY = "omnigent:expanded-huddles";
// A huddle deleted while expanded never leaves the list, so keep only the newest ids.
const MAX_STORED = 200;

const listeners = new Set<() => void>();
let expanded: ReadonlySet<string> | null = null;

function read(): ReadonlySet<string> {
  if (expanded === null) {
    let stored: unknown = null;
    try {
      stored = JSON.parse(window.localStorage.getItem(STORAGE_KEY) ?? "null");
    } catch {
      // Unreadable storage starts with every huddle folded.
    }
    expanded = new Set(
      Array.isArray(stored) ? stored.filter((id): id is string => typeof id === "string") : [],
    );
  }
  return expanded;
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

/** The ids of the huddles whose agents are shown in the sidebar. */
export function useExpandedHuddles(): ReadonlySet<string> {
  return useSyncExternalStore(subscribe, read);
}

/** Show or fold away a huddle's agents in the sidebar. */
export function toggleHuddleExpanded(huddleId: string): void {
  const next = new Set(read());
  if (!next.delete(huddleId)) next.add(huddleId);
  expanded = next;
  try {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify([...next].slice(-MAX_STORED)));
  } catch {
    // This is a local navigation preference; losing it is fine.
  }
  for (const listener of listeners) listener();
}
