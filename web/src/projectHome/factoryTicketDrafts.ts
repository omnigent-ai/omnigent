// Unsent Factory ticket text, kept for this window in its sessionStorage per signed-in person,
// project and ticket, so a reload or an open chat doesn't lose it. Another person's drafts are
// never read, closing the window lets them all go, and a ticket's or project's go once the
// viewer can no longer read it.

import { useCallback, useState, useSyncExternalStore } from "react";
import { z } from "zod";
import { getIdentityStatus, subscribeIdentity } from "@/lib/identity";
import { useWorkspaceDraftOwner } from "@/lib/workspaceDraftOwner";
import { createWindowDrafts } from "@/pullRequestReviews/reviewDraftStorage";

const NEW_TICKET = "new";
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

/** Drop the drafts for *projectId*, or for one of its tickets, once the viewer can't read it. */
export function dropFactoryDrafts(projectId: string, ticketId?: string) {
  for (const { key } of drafts.loadAll()) {
    const scope = scopeOf(key);
    if (scope && scope[1] === projectId && (ticketId === undefined || scope[2] === ticketId)) {
      drafts.save(key, null);
    }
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
  // Heard as it settles, since a single-user server's answer leaves the owner unchanged.
  const known = useSyncExternalStore(subscribeIdentity, signInKnown, () => false);
  const place = JSON.stringify([projectId, ticketId ?? NEW_TICKET, field]);
  const key = JSON.stringify([owner, projectId, ticketId ?? NEW_TICKET, field]);
  const [draft, setDraft] = useState(() => ({
    key,
    place,
    known,
    text: known ? readDraft(key) : "",
  }));
  if (draft.key !== key || draft.known !== known) {
    const stored = known ? readDraft(key) : "";
    // Only text typed before sign-in was known moves, and only to the same form.
    const moved = !draft.known && known && draft.place === place && !stored ? draft.text : "";
    if (moved) writeDraft(key, moved);
    const kept = !known && draft.key === key ? draft.text : stored;
    setDraft({ key, place, known, text: moved || kept });
  }
  const current = draft.key === key && draft.known === known;
  const text = current ? draft.text : known ? readDraft(key) : "";
  const update = useCallback(
    (next: string | ((current: string) => string)) =>
      setDraft((state) => {
        const base = state.key === key ? state.text : known ? readDraft(key) : "";
        const value = typeof next === "function" ? next(base) : next;
        // Written here, not after render, so a post that lands after the panel closes still clears it.
        if (known) writeDraft(key, value);
        return { key, place, known, text: value };
      }),
    [key, place, known],
  );
  return [text, update];
}
