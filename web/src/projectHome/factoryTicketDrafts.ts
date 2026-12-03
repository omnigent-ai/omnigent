// Unsent Factory ticket text, kept in this window's sessionStorage per signed-in person, project
// and ticket. Others' drafts are never read; a window's go when it closes, and a ticket's or
// project's once the viewer is refused it.

import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from "react";
import { z } from "zod";
import { getIdentityStatus, subscribeIdentity } from "@/lib/identity";
import { ApiError } from "@/lib/sessionsApi";
import { draftOwner, useWorkspaceDraftOwner } from "@/lib/workspaceDraftOwner";
import { createWindowDrafts } from "@/pullRequestReviews/reviewDraftStorage";

const NEW_TICKET = "new";
/** Orders every draft change in this window, so an older one can tell a newer one came. */
let lastVersion = 0;
const drafts = createWindowDrafts({ namespace: "factory-tickets", schema: z.string() });

/** What a draft is for: a ticket's comment, or a new ticket's title or description. */
export type FactoryDraftField = "comment" | "title" | "description";

/** Whose draft it is, and for what: a project, a ticket (or the new-ticket form) and a field. */
type DraftScope = [owner: string, projectId: string, ticket: string, field: string];

function scopeOf(key: string): DraftScope | null {
  try {
    const scope: unknown = JSON.parse(key);
    return Array.isArray(scope) &&
      scope.length === 4 &&
      scope.every((part) => typeof part === "string")
      ? (scope as DraftScope)
      : null;
  } catch {
    return null;
  }
}

function readDraft(key: string): string {
  return drafts.loadAll().find((draft) => draft.key === key)?.value ?? "";
}

/** Keep *text* under *key*; blank text removes the draft. */
function writeDraft(key: string, text: string) {
  drafts.save(key, text.trim() ? text : null);
}

/** Drop *owner*'s drafts for *projectId*, or for one of its tickets. */
export function dropFactoryDrafts(projectId: string, ticketId?: string, owner = draftOwner()) {
  for (const { key } of drafts.loadAll()) {
    const scope = scopeOf(key);
    const matches =
      scope !== null &&
      scope[0] === owner &&
      scope[1] === projectId &&
      (ticketId === undefined || scope[2] === ticketId);
    if (matches) drafts.save(key, null);
  }
}

/**
 * Drop the drafts of *owner*, who made a read that failed with *error*, if it refused them the
 * project or ticket (403 or 404). An expired sign-in (401) keeps them for after signing in again.
 */
export function dropDraftsOnRefusal(
  error: unknown,
  owner: string,
  projectId: string,
  ticketId?: string,
) {
  if (error instanceof ApiError && (error.status === 403 || error.status === 404)) {
    dropFactoryDrafts(projectId, ticketId, owner);
  }
}

/** Removes every Factory draft this window kept, for tests starting afresh. */
export function clearFactoryDraftsForTests() {
  drafts.clearForTests();
}

/** Whether the server has said who's signed in, so drafts can be kept for that person. */
function signInKnown(): boolean {
  const { kind } = getIdentityStatus();
  return kind === "signedIn" || kind === "signedOut";
}

interface Draft {
  key: string;
  place: string;
  known: boolean;
  text: string;
  /** When this text was set, so a save queued for an older one can tell it's been overtaken. */
  version: number;
  /** Text typed before sign-in was known, still to be saved for the person. */
  moved?: boolean;
}

/**
 * Text kept as a draft for the viewer's *field* on *projectId*'s ticket *ticketId* (or the
 * new-ticket form), read again whenever the person, project or ticket changes. Until sign-in
 * is known the text lives only in the form, and then moves to the person's draft.
 */
export function useFactoryDraft(
  projectId: string,
  ticketId: string | null,
  field: FactoryDraftField,
): [string, (update: string | ((current: string) => string)) => void] {
  const owner = useWorkspaceDraftOwner();
  // The owner can stay the same when sign-in settles, as on a single-user server, so the
  // settling itself is heard here.
  const known = useSyncExternalStore(subscribeIdentity, signInKnown, () => false);
  const place = JSON.stringify([projectId, ticketId ?? NEW_TICKET, field]);
  const key = JSON.stringify([owner, projectId, ticketId ?? NEW_TICKET, field]);
  const [draft, setDraft] = useState<Draft>(() => ({
    key,
    place,
    known,
    text: known ? readDraft(key) : "",
    version: ++lastVersion,
  }));
  if (draft.key !== key || draft.known !== known) {
    const stored = known ? readDraft(key) : "";
    // Only text typed before sign-in was known moves, and only to the same form.
    const moved = !draft.known && known && draft.place === place && !stored ? draft.text : "";
    const kept = !known && draft.key === key ? draft.text : stored;
    // Moved text keeps the age of what was typed, so an edit made after it still counts as newer.
    const version = moved ? draft.version : ++lastVersion;
    setDraft({ key, place, known, text: moved || kept, version, moved: moved !== "" });
  }
  // The latest text, for updates that come after a render or once the form has closed.
  const latest = useRef(draft);
  useEffect(() => {
    // An edit made before this effect ran is newer, and has saved itself already.
    if (latest.current.version > draft.version) return;
    latest.current = draft;
    if (draft.moved && draft.known) writeDraft(draft.key, draft.text);
  }, [draft]);
  const current = draft.key === key && draft.known === known;
  const text = current ? draft.text : known ? readDraft(key) : "";
  const update = useCallback(
    (next: string | ((current: string) => string)) => {
      const state = latest.current;
      // An update made just before sign-in settled lands where the text went: the person's draft.
      const target = state.place === place && state.known && !known ? state : { key, known };
      const base =
        state.key === target.key ? state.text : target.known ? readDraft(target.key) : "";
      const value = typeof next === "function" ? next(base) : next;
      // Saved here rather than in a render, so a post that lands after the form closed still clears it.
      if (target.known) writeDraft(target.key, value);
      latest.current = {
        key: target.key,
        place,
        known: target.known,
        text: value,
        version: ++lastVersion,
      };
      setDraft(latest.current);
    },
    [key, place, known],
  );
  return [text, update];
}
