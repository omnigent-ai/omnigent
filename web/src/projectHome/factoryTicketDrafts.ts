// Unsent Factory ticket text, kept in this window's sessionStorage per signed-in person, project
// and ticket. Every open form shows the same draft. Others' drafts are never read; a window's go
// when it closes, and a ticket's or project's once the viewer is refused it.

import { useCallback, useLayoutEffect, useSyncExternalStore } from "react";
import { z } from "zod";
import { getIdentityStatus, subscribeIdentity } from "@/lib/identity";
import { ApiError } from "@/lib/sessionsApi";
import {
  SIGNED_OUT_DRAFT_OWNER,
  draftOwner,
  useWorkspaceDraftOwner,
} from "@/lib/workspaceDraftOwner";
import { createWindowDrafts } from "@/pullRequestReviews/reviewDraftStorage";

const NEW_TICKET = "new";
const drafts = createWindowDrafts({ namespace: "factory-tickets", schema: z.string() });
/** Text shown but not stored: blank, refused by storage, or typed *early*, before sign-in. */
const unstored = new Map<string, { text: string; early: boolean; exact?: boolean }>();
/** Early text added after a saved draft, by key, so sending it can still leave the saved draft. */
const joinedEarly = new Map<string, { saved: string; added: string; joined: string }>();
/** Early values sent before sign-in settled, by key; the stored draft each replaced goes once it
 * does, unless it's stored again first. */
const sentBeforeSettling = new Set<string>();
const listeners = new Set<() => void>();
/** Counts drops, so a writer made before one can tell its drafts went. */
let drops = 0;
/** The latest drop of each owner's project, or of one of its tickets. */
const droppedAt = new Map<string, number>();

/** Fields that hold one value, where early text replaces the saved draft instead of joining it. */
const SINGLE_VALUE_FIELDS: ReadonlySet<string> = new Set([
  "pullRequestUrl",
  "kind",
] satisfies FactoryDraftField[]);

/** A ticket's comment or PR URL, or a new ticket's title, description or kind. */
export type FactoryDraftField = "comment" | "title" | "description" | "kind" | "pullRequestUrl";

/** Whose draft it is, and for what: a project, a ticket (or the new-ticket form) and a field. */
type DraftScope = [owner: string, projectId: string, ticket: string, field: string];

function keyOf(owner: string, projectId: string, ticketId: string | null, field: string) {
  return JSON.stringify([owner, projectId, ticketId ?? NEW_TICKET, field]);
}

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

function subscribeDrafts(listener: () => void) {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

function changed() {
  for (const listener of listeners) listener();
}

/** The draft under *key*, which is stored only once sign-in is *known*. */
function textOf(key: string, known: boolean): string {
  const shown = unstored.get(key);
  if (shown) return shown.text;
  return known ? (drafts.loadAll().find((draft) => draft.key === key)?.value ?? "") : "";
}

/** The draft under *key* as written, or null when there's none. */
function valueOf(key: string, known: boolean): string | null {
  const shown = unstored.get(key);
  if (shown) return shown.text;
  if (!known) return null;
  return storedValue(key);
}

function removeDraft(key: string, known: boolean) {
  if (valueOf(key, known) === null) return;
  if (known) drafts.save(key, null);
  unstored.delete(key);
  stopSettlingIfDone();
  changed();
}

/** Keep *text* under *key*; blank text is shown but not kept, and "" removes the draft. */
function save(key: string, text: string, known: boolean) {
  if (text === "") return removeDraft(key, known);
  if (known) keepNewerWrite(key);
  const blank = text.trim() === "";
  // Blank text kept as written by useFactoryDraftValue still stops being kept once written here.
  const keptBlank = blank && unstored.get(key)?.exact === true;
  if (textOf(key, known) === text && !keptBlank && !(blank && known && storedValue(key) !== null)) {
    return;
  }
  const stored = known && !blank && drafts.save(key, text) === "saved";
  if (known && !stored) drafts.save(key, null);
  if (stored) unstored.delete(key);
  else unstored.set(key, { text, early: !known });
  if (!known) settleOnceSignedIn();
  else stopSettlingIfDone();
  changed();
}

function storedValue(key: string): string | null {
  return drafts.loadAll().find((draft) => draft.key === key)?.value ?? null;
}

/** Keep *value* under *key* exactly as written, "" included; null removes the draft. */
function saveValue(key: string, value: string | null, known: boolean) {
  if (value === null) return removeDraft(key, known);
  if (known) keepNewerWrite(key);
  // Blank text the plain hook only showed is now kept as written.
  const shown = unstored.get(key);
  if (valueOf(key, known) === value && (!shown || shown.exact)) return;
  const stored = known && drafts.save(key, value) === "saved";
  // A copy kept earlier mustn't come back on reload in place of text storage refused.
  if (known && !stored) drafts.save(key, null);
  if (stored) unstored.delete(key);
  else unstored.set(key, { text: value, early: !known, exact: true });
  if (known) stopSettlingIfDone();
  else settleOnceSignedIn();
  changed();
}

let stopAwaitingSettle: (() => void) | null = null;

/** Store early text for its person once sign-in is known, even if every form has closed. */
function settleOnceSignedIn() {
  stopAwaitingSettle ??= subscribeIdentity(() => {
    if (!signInKnown()) return;
    settleEarlyText();
    stopSettlingIfDone();
  });
}

/** Stop listening once no early text or sent value is left to settle. */
function stopSettlingIfDone() {
  if (!stopAwaitingSettle || sentBeforeSettling.size > 0) return;
  for (const { early } of unstored.values()) if (early) return;
  stopAwaitingSettle();
  stopAwaitingSettle = null;
}

/**
 * Move text typed before sign-in was known to the person's draft: typed text after any they
 * already have, and a value written whole in place of it. Text typed as a known person waits
 * for that person; only text typed before anyone was known goes to whoever signs in.
 */
function settleEarlyText() {
  const owner = draftOwner();
  let moved = false;
  // Stored drafts that sent values replaced go first; early text typed since takes their place.
  for (const key of sentBeforeSettling) {
    const target = settledKey(key, owner);
    if (!target) continue;
    sentBeforeSettling.delete(key);
    drafts.save(target, null);
    moved = true;
  }
  for (const [key, { text, early, exact }] of unstored) {
    const scope = scopeOf(key);
    if (!early || !scope) continue;
    const [typedAs, projectId, ticket, field] = scope;
    if (typedAs !== owner && typedAs !== SIGNED_OUT_DRAFT_OWNER) continue;
    unstored.delete(key);
    const target = keyOf(owner, projectId, ticket, field);
    const kept = textOf(target, true);
    if (exact) {
      // A value written whole replaces the saved one; one cleared on purpose is kept only when
      // nothing is saved, so text is never lost to a blank.
      if (text.trim() || valueOf(target, true) === null) saveValue(target, text, true);
    } else if (text.trim() && kept.trim() !== text.trim()) {
      // Only the same text again is left out; any other is kept, even part of the saved draft.
      // Neither is lost: a title is one line, so it joins with a space. A field holding one
      // value, such as a link, takes the newest instead.
      const joined =
        kept.trim() && !SINGLE_VALUE_FIELDS.has(field)
          ? `${kept.trimEnd()}${field === "title" ? " " : "\n\n"}${text}`
          : text;
      if (joined !== text) joinedEarly.set(target, { saved: kept, added: text, joined });
      save(target, joined, true);
    }
    moved = true;
  }
  stopSettlingIfDone();
  if (moved) changed();
}

/** Where early text under *key* goes once sign-in settles as *owner*, or null if it waits. */
function settledKey(key: string, owner: string): string | null {
  const scope = scopeOf(key);
  if (!scope || (scope[0] !== owner && scope[0] !== SIGNED_OUT_DRAFT_OWNER)) return null;
  return keyOf(owner, scope[1], scope[2], scope[3]);
}

/** A stored write to *key*, even of its current text, is newer than any early value sent. */
function keepNewerWrite(key: string) {
  const owner = scopeOf(key)?.[0];
  if (owner === undefined) return;
  for (const sent of sentBeforeSettling) {
    if (settledKey(sent, owner) === key) sentBeforeSettling.delete(sent);
  }
  stopSettlingIfDone();
}

/** A field's text as the server gets it: titles and comments trimmed, descriptions as written. */
function asSent(field: string, text: string) {
  return field === "description" ? text : text.trim();
}

/** Whether *key*'s project or ticket was dropped after drop number *since*. */
function droppedSince(key: string, since: number): boolean {
  const scope = scopeOf(key);
  if (!scope) return false;
  const [owner, projectId, ticket] = scope;
  const latest = Math.max(
    droppedAt.get(JSON.stringify([owner, projectId])) ?? 0,
    droppedAt.get(JSON.stringify([owner, projectId, ticket])) ?? 0,
  );
  return latest > since;
}

interface DraftWriter {
  key: string;
  known: boolean;
  /** The drops made before the writer, which it can outlive but not undo. */
  since: number;
}

/** Where *writer*'s update lands now, or null when its drafts were dropped since. */
function targetOf(writer: DraftWriter): { key: string; known: boolean } | null {
  let { key, known } = writer;
  const scope = scopeOf(key);
  if (!known && scope && signInKnown()) {
    // Text typed before sign-in settled went to the person's draft, and so does this update.
    settleEarlyText();
    key = keyOf(draftOwner(), scope[1], scope[2], scope[3]);
    known = true;
  }
  // A post that lands after its drafts were dropped can't bring them back.
  return droppedSince(key, writer.since) ? null : { key, known };
}

function updateDraft(writer: DraftWriter, next: string | ((current: string) => string)) {
  const target = targetOf(writer);
  if (!target) return;
  const { key, known } = target;
  save(key, typeof next === "function" ? next(textOf(key, known)) : next, known);
}

/**
 * Whose drafts a form sent, or a read was for, taken when it starts: for clearing them once
 * the server has them, or dropping them if it refuses the read.
 */
export interface FactoryDraftSender {
  owner: string;
  known: boolean;
}

export function factoryDraftSender(): FactoryDraftSender {
  return { owner: draftOwner(), known: signInKnown() };
}

/**
 * Clear *sender*'s drafts for the fields a form *sent*, once sent, unless any changed meanwhile,
 * in that form or another one opened since. A change the server wouldn't get doesn't count.
 */
export function clearSentFactoryDrafts(
  projectId: string,
  ticketId: string | null,
  sent: Partial<Record<FactoryDraftField, string>>,
  sender: FactoryDraftSender,
) {
  let { owner, known } = sender;
  const sentEarly = !known;
  if (sentEarly && signInKnown()) {
    settleEarlyText();
    // Text sent before anyone was known has moved to whoever signed in; a known sender's waits
    // for them.
    const now = draftOwner();
    if (owner === SIGNED_OUT_DRAFT_OWNER || owner === now) {
      owner = now;
      known = true;
    }
  }
  // What each field keeps once sent: nothing, or the saved draft that early text was added to.
  const left = Object.entries(sent).map(([field, text]) => {
    const key = keyOf(owner, projectId, ticketId, field);
    const current = textOf(key, known);
    if (asSent(field, current) === asSent(field, text)) return { key, field, rest: "" };
    // A field sent blank before sign-in settled only hid the saved draft, which stays as is.
    if (sentEarly && !text.trim()) return { key, field, rest: null };
    const join = sentEarly ? joinedEarly.get(key) : undefined;
    const sentJoined =
      join?.joined === current && asSent(field, join.added) === asSent(field, text);
    return sentJoined ? { key, field, rest: join.saved } : null;
  });
  if (left.every((field) => field !== null)) {
    for (const { key, field, rest } of left) {
      joinedEarly.delete(key);
      if (rest === null) continue;
      // Sent in place of a saved link or edit, which mustn't come back once sign-in settles.
      const replaced = !known && replacesSaved(key, field);
      save(key, rest, known);
      if (replaced) {
        sentBeforeSettling.add(key);
        settleOnceSignedIn();
      }
    }
  }
}

/** Whether sending early text under *key* supersedes the saved draft it would settle over. */
function replacesSaved(key: string, field: string) {
  const shown = unstored.get(key);
  if (shown?.early !== true) return false;
  // A value written whole, even a cleared one, or a link; other text joins the saved draft.
  return shown.exact === true || (SINGLE_VALUE_FIELDS.has(field) && shown.text.trim() !== "");
}

/** Drop *owner*'s drafts for *projectId*, or for one of its tickets. */
export function dropFactoryDrafts(projectId: string, ticketId?: string, owner = draftOwner()) {
  drops += 1;
  droppedAt.set(
    JSON.stringify(ticketId === undefined ? [owner, projectId] : [owner, projectId, ticketId]),
    drops,
  );
  // Text typed before sign-in was known goes too, whoever it would have moved to.
  const matches = (key: string, early = false) => {
    const scope = scopeOf(key);
    return (
      scope !== null &&
      (early || scope[0] === owner) &&
      scope[1] === projectId &&
      (ticketId === undefined || scope[2] === ticketId)
    );
  };
  for (const { key } of drafts.loadAll()) if (matches(key)) drafts.save(key, null);
  for (const [key, { early }] of unstored) if (matches(key, early)) unstored.delete(key);
  // Sent values stay marked: removing a draft dropped here once sign-in settles changes nothing.
  stopSettlingIfDone();
  for (const key of joinedEarly.keys()) if (matches(key)) joinedEarly.delete(key);
  changed();
}

/** Projects and tickets refused to reads made before sign-in was known, to drop once it is. */
const refusedBeforeSignIn: { projectId: string; ticketId?: string }[] = [];
let stopAwaitingSignIn: (() => void) | null = null;

/** Drop these drafts for whoever this window signs in as, as soon as that's known. */
function dropOnceSignedIn(projectId: string, ticketId?: string) {
  // One entry per project or ticket, however often it's refused before sign-in settles.
  const queued = refusedBeforeSignIn.some(
    (refused) => refused.projectId === projectId && refused.ticketId === ticketId,
  );
  if (!queued) refusedBeforeSignIn.push({ projectId, ticketId });
  stopAwaitingSignIn ??= subscribeIdentity(() => {
    if (!signInKnown()) return;
    stopAwaitingSignIn?.();
    stopAwaitingSignIn = null;
    const owner = draftOwner();
    for (const refused of refusedBeforeSignIn.splice(0)) {
      dropFactoryDrafts(refused.projectId, refused.ticketId, owner);
    }
  });
}

/**
 * Drop the drafts of whoever made a read that failed with *error*, if it refused them the
 * project or ticket (403 or 404). *reader* is who that was when the read started. A read
 * started before anyone was known was made for whoever this window signs in as, so their
 * drafts go too, once that's known. An expired sign-in (401) keeps them for after signing in.
 */
export function dropDraftsOnRefusal(
  error: unknown,
  reader: FactoryDraftSender,
  projectId: string,
  ticketId?: string,
) {
  if (!(error instanceof ApiError && (error.status === 403 || error.status === 404))) return;
  dropFactoryDrafts(projectId, ticketId, reader.owner);
  // Only a read started before anyone was known is for whoever signs in, as with early text.
  if (reader.known || reader.owner !== SIGNED_OUT_DRAFT_OWNER) return;
  if (signInKnown()) dropFactoryDrafts(projectId, ticketId, draftOwner());
  else dropOnceSignedIn(projectId, ticketId);
}

/** Removes every Factory draft this window kept, for tests starting afresh. */
export function clearFactoryDraftsForTests() {
  drafts.clearForTests();
  unstored.clear();
  joinedEarly.clear();
  sentBeforeSettling.clear();
  refusedBeforeSignIn.length = 0;
  stopAwaitingSignIn?.();
  stopAwaitingSignIn = null;
  stopAwaitingSettle?.();
  stopAwaitingSettle = null;
  changed();
}

/** Whether the server has said who's signed in, so drafts can be kept for that person. */
function signInKnown(): boolean {
  const { kind } = getIdentityStatus();
  return kind === "signedIn" || kind === "signedOut";
}

const noDrops = () => 0;

/**
 * The viewer's draft for *field* on *projectId*'s ticket *ticketId* (or the new-ticket form),
 * shared by every form showing it. Until sign-in is known it isn't stored, and then it moves
 * to the person's draft.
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
  const key = keyOf(owner, projectId, ticketId, field);
  const text = useSyncExternalStore(
    subscribeDrafts,
    () => textOf(key, known),
    () => "",
  );
  const since = useSyncExternalStore(subscribeDrafts, () => drops, noDrops);
  useLayoutEffect(() => {
    if (known) settleEarlyText();
  }, [known, owner]);
  // Applied to the draft as it stands when called, so a setter kept past its form can't undo
  // edits made in a form opened since, nor bring back drafts dropped after it was made.
  const update = useCallback(
    (next: string | ((current: string) => string)) => updateDraft({ key, known, since }, next),
    [key, known, since],
  );
  return [text, update];
}

/**
 * Like useFactoryDraft, but tells a draft that isn't there (null) from one cleared on purpose
 * (""), for forms that start from the ticket's own values. A value is kept exactly as written;
 * `update(null)` discards the draft. Same keys, owners, drops and sign-in rules.
 */
export function useFactoryDraftValue(
  projectId: string,
  ticketId: string | null,
  field: FactoryDraftField,
): [string | null, (next: string | null | ((current: string | null) => string | null)) => void] {
  const owner = useWorkspaceDraftOwner();
  const known = useSyncExternalStore(subscribeIdentity, signInKnown, () => false);
  const key = keyOf(owner, projectId, ticketId, field);
  const value = useSyncExternalStore(
    subscribeDrafts,
    () => valueOf(key, known),
    () => null,
  );
  const since = useSyncExternalStore(subscribeDrafts, () => drops, noDrops);
  useLayoutEffect(() => {
    if (known) settleEarlyText();
  }, [known, owner]);
  const update = useCallback(
    (next: string | null | ((current: string | null) => string | null)) => {
      const target = targetOf({ key, known, since });
      if (target)
        saveValue(
          target.key,
          typeof next === "function" ? next(valueOf(target.key, target.known)) : next,
          target.known,
        );
    },
    [key, known, since],
  );
  return [value, update];
}

/** A refusal starts a fresh media queue as well as dropping the text draft. */
export function factoryDraftRevision(projectId: string, ticketId: string | null, owner: string) {
  return Math.max(
    droppedAt.get(JSON.stringify([owner, projectId])) ?? 0,
    droppedAt.get(JSON.stringify([owner, projectId, ticketId ?? NEW_TICKET])) ?? 0,
  );
}

export function useFactoryDraftRevision(projectId: string, ticketId: string | null) {
  const owner = useWorkspaceDraftOwner();
  return useSyncExternalStore(
    subscribeDrafts,
    () => factoryDraftRevision(projectId, ticketId, owner),
    noDrops,
  );
}
