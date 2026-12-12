// A floating launch's first message, shown in the session it opened until its own copy takes its
// place. Kept outside the chat store: no snapshot bind, eviction or send touches it, and the panel
// posts the message, so it never enters the send machinery.
import { useSyncExternalStore } from "react";

import type { AnyBlock } from "@/lib/blocks";

export interface LaunchNote {
  stableId: string;
  text: string;
  files: File[];
}

const notes = new Map<string, LaunchNote>();
const listeners = new Set<() => void>();

function changed(): void {
  for (const listener of listeners) listener();
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

/** Shows a launch note on its session, in place of any note it had. */
export function setLaunchNote(sessionId: string, note: LaunchNote): void {
  notes.set(sessionId, note);
  changed();
}

/** Takes a session's note back, when it is the note with this stable id. */
export function withdrawLaunchNote(sessionId: string, stableId: string): void {
  if (notes.get(sessionId)?.stableId !== stableId) return;
  notes.delete(sessionId);
  changed();
}

/** Drops a session's note once its message is in the transcript. */
export function forgetLaunchNote(sessionId: string): void {
  if (notes.delete(sessionId)) changed();
}

/** The note a session holds, if any. */
export function launchNoteFor(sessionId: string | null | undefined): LaunchNote | undefined {
  return sessionId ? notes.get(sessionId) : undefined;
}

/** Whether a transcript holds a user's message, which ends a launch's note. */
export function hasCommittedUserMessage(blocks: readonly AnyBlock[]): boolean {
  return blocks.some((block) => block.type === "user_message");
}

/**
 * The note to show: none once the transcript holds a message or the server holds one pending, so
 * the note never sits beside its own copy.
 */
export function shownLaunchNote(
  note: LaunchNote | undefined,
  state: { hasCommitted: boolean; pendingCount: number },
): LaunchNote | null {
  if (note === undefined || state.hasCommitted || state.pendingCount > 0) return null;
  return note;
}

/** A session's note, for a component to render; re-renders when the notes change. */
export function useLaunchNoteFor(sessionId: string | null | undefined): LaunchNote | undefined {
  return useSyncExternalStore(subscribe, () => launchNoteFor(sessionId));
}
