// A floating launch's first message, shown in the session it opened until its own copy takes its
// place. Display only: it never enters the send machinery, and it doesn't hold a queued send. It
// ends on the first committed user message, on a withdraw, or after NOTE_SHOW_MS, so it can't stick.
import { useSyncExternalStore } from "react";

import type { AnyBlock } from "@/lib/blocks";

/** How long a note shows at most, so a copy that never arrives can't keep it on screen. */
export const NOTE_SHOW_MS = 60_000;

export interface LaunchNote {
  stableId: string;
  text: string;
  files: File[];
}

const notes = new Map<string, LaunchNote>();
const expiries = new Map<string, ReturnType<typeof setTimeout>>();
const listeners = new Set<() => void>();

function changed(): void {
  for (const listener of listeners) listener();
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

/** Ends a session's note, and its expiry, when it is still the note given. */
function end(sessionId: string): boolean {
  clearTimeout(expiries.get(sessionId));
  expiries.delete(sessionId);
  return notes.delete(sessionId);
}

/** Shows a launch note on its session, in place of any note it had. */
export function setLaunchNote(sessionId: string, note: LaunchNote): void {
  end(sessionId);
  notes.set(sessionId, note);
  expiries.set(
    sessionId,
    setTimeout(() => {
      expiries.delete(sessionId);
      if (notes.get(sessionId) === note) {
        notes.delete(sessionId);
        changed();
      }
    }, NOTE_SHOW_MS),
  );
  changed();
}

/** Takes a session's note back, when it is the note with this stable id. */
export function withdrawLaunchNote(sessionId: string, stableId: string): void {
  if (notes.get(sessionId)?.stableId !== stableId) return;
  end(sessionId);
  changed();
}

/** Drops a session's note once its message is in the transcript. */
export function forgetLaunchNote(sessionId: string): void {
  if (end(sessionId)) changed();
}

/** Clears every note and its expiry; for tests that show notes. */
export function resetLaunchNotesForTest(): void {
  for (const timer of expiries.values()) clearTimeout(timer);
  expiries.clear();
  notes.clear();
  changed();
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
