// Links a space to its newly created session and discards an unbuilt space left unsent.
import { useEffect } from "react";
import { type QueryClient, useQueryClient } from "@tanstack/react-query";

import { useLocation, useRebasePath, useReplaceSearchParams } from "@/lib/routing";
import { noteSpaceStartFailed, requestSpaceRailTab } from "@/lib/spaceRailTabs";
import { discardUnbuiltSpace, getSpace, getSpaceSession } from "@/spaces/api/spaceApi";
import { SPACE_START_PARAM, sessionIdFromPath } from "@/spaces/host/spacePages";
import {
  acknowledgeStartedSpaceInput,
  adoptStartedSpaceSession,
  forgetUnrecordedDeliveries,
  isStartedSessionId,
  spaceRailKey,
  keepUnrecordedDeliveries,
  recordUnrecordedDeliveries,
  setSpaceSessionStarting,
} from "@/spaces/host/spaceSession";
import {
  acceptedFirstInput,
  onFirstInputAccepted,
  onSessionCreatedHere,
  onSessionCreationAttempt,
} from "@/lib/sessionCreations";
import { invalidateSpaces, useSpacesEnabled } from "./spaceQueries";

// The space whose New session this tab is on, until it starts a session or goes elsewhere.
let starting: { spaceId: string } | null = null;
// Creates that began on a space's New session, by attempt number: the session each makes is
// that space's, whatever page the viewer is on by then.
// `wasUnbuilt` says whether the attempt took the space's unbuilt mark, so a failed attempt
// gives back only a mark it took and never marks an existing space for deletion.
const attempts = new Map<number, { spaceId: string; fullScreen: boolean; wasUnbuilt: boolean }>();
// Sessions an attempt made for a space, by session ID, until linking them succeeds; a page
// that shows the session again retries a link that failed.
const madeFor = new Map<string, { spaceId: string; fullScreen: boolean }>();
// Sessions an attempt made for a space whose requests aren't counted delivered yet: that
// waits for both the link to the space (the server takes deliveries only for its space
// session) and the server accepting a first message, whose text says which requests it had.
const awaitingInput = new Map<
  string,
  { spaceId: string; linked: boolean; accepted: string | null | undefined }
>();
// Space and session pairs linked or being linked, so a page that sees the session again does
// nothing.
const adopted = new Set<string>();
// Spaces this tab created for New session to build, until a session adopts them.
const unbuilt = new Set<string>();
// Spaces filling the screen beside New session: the session started there shows them full
// screen too, so creating it from the Create session menu keeps the view.
const fullScreenStarts = new Set<string>();
let listening = false;
// Discards waiting on the server, by space: going back to the space's New session, a create
// beginning for it or a session adopting it takes the space out, so the discard stops.
const discarding = new Map<string, number>();
let discardCount = 0;

function stopDiscard(spaceId: string): boolean {
  return discarding.delete(spaceId);
}

/** Notes whether the space beside New session fills the screen, for the session started there. */
export function noteSpaceStartFullScreen(spaceId: string, fullScreen: boolean): void {
  if (fullScreen) fullScreenStarts.add(spaceId);
  else fullScreenStarts.delete(spaceId);
}

/** Marks a space as created for New session to build; it goes again if New session is left. */
export function rememberUnbuiltSpace(spaceId: string): void {
  unbuilt.add(spaceId);
}

function creating(spaceId: string): boolean {
  for (const attempt of attempts.values()) if (attempt.spaceId === spaceId) return true;
  return false;
}

async function discardIfUnbuilt(spaceId: string, queryClient: QueryClient): Promise<void> {
  // A sent Build whose session is still being created keeps its space.
  if (creating(spaceId) || !unbuilt.delete(spaceId)) return;
  const token = ++discardCount;
  discarding.set(spaceId, token);
  // Still to be deleted: the viewer hasn't returned to its New session and no create or
  // session has taken it since this discard began.
  const stillDiscarding = () =>
    discarding.get(spaceId) === token && !creating(spaceId) && starting?.spaceId !== spaceId;
  try {
    const space = await getSpace(spaceId);
    if (!stillDiscarding()) return;
    if (space.published_revision !== null || !space.permissions.manage) return;
    if ((await getSpaceSession(spaceId)) !== null) return;
    if (!stillDiscarding()) return;
    // Checked again on the server with the delete: another tab may publish or adopt it.
    if (await discardUnbuiltSpace(spaceId)) invalidateSpaces(queryClient);
  } catch {
    // It stays in the list, unpublished; the viewer can delete it there.
  } finally {
    if (discarding.get(spaceId) === token) discarding.delete(spaceId);
  }
}

/**
 * Stops treating New session as started from `spaceId`, as when its panel is closed or the
 * space is deleted, so the next session started there stays plain.
 */
export function leaveSpaceStart(spaceId: string, queryClient: QueryClient): void {
  if (starting?.spaceId === spaceId) starting = null;
  fullScreenStarts.delete(spaceId);
  void discardIfUnbuilt(spaceId, queryClient);
}

/** Forgets every started space; for tests. */
export function resetSpaceStarts(): void {
  for (const attempt of attempts.values()) setSpaceSessionStarting(attempt.spaceId, false);
  for (const waiting of awaitingInput.values()) setSpaceSessionStarting(waiting.spaceId, false);
  starting = null;
  attempts.clear();
  madeFor.clear();
  adopted.clear();
  unbuilt.clear();
  fullScreenStarts.clear();
  discarding.clear();
  awaitingInput.clear();
  forgetUnrecordedDeliveries();
}

function beginSpaceStart(spaceId: string, queryClient: QueryClient): void {
  if (starting?.spaceId === spaceId) return;
  if (starting !== null) leaveSpaceStart(starting.spaceId, queryClient);
  // Back on New session before the discard finished: the space is unbuilt again.
  if (stopDiscard(spaceId)) unbuilt.add(spaceId);
  starting = { spaceId };
}

// A create began, or failed. One that begins while a space's New session is open is that
// space's; a failed one links nothing, and the space waits for the next attempt.
function onAttempt(attempt: number, outcome: "begun" | "failed"): void {
  if (outcome === "failed") {
    const failed = attempts.get(attempt);
    attempts.delete(attempt);
    // Build's space stays unbuilt: leaving New session deletes it as if Build was never sent.
    if (failed?.wasUnbuilt) unbuilt.add(failed.spaceId);
    if (failed !== undefined && !creating(failed.spaceId)) {
      setSpaceSessionStarting(failed.spaceId, false);
    }
    return;
  }
  if (starting === null) return;
  const spaceId = starting.spaceId;
  const wasUnbuilt = unbuilt.delete(spaceId) || stopDiscard(spaceId);
  attempts.set(attempt, { spaceId, fullScreen: fullScreenStarts.has(spaceId), wasUnbuilt });
  // The space waits from Create session until its session has its requests.
  setSpaceSessionStarting(spaceId, true);
}

// Resolves once this try at linking them has ended, whether it linked them or not.
function adopt(spaceId: string, sessionId: string, fullScreen: boolean): Promise<void> {
  const pair = `${spaceId}\n${sessionId}`;
  if (adopted.has(pair)) return Promise.resolve();
  adopted.add(pair);
  if (starting?.spaceId === spaceId) starting = null;
  unbuilt.delete(spaceId);
  stopDiscard(spaceId);
  fullScreenStarts.delete(spaceId);
  madeFor.set(sessionId, { spaceId, fullScreen });
  // A link tried again keeps what the first try learned of the session's first message.
  if (!awaitingInput.has(sessionId)) {
    awaitingInput.set(sessionId, {
      spaceId,
      linked: false,
      accepted: acceptedFirstInput(sessionId),
    });
  }
  return (
    adoptStartedSpaceSession(spaceId, sessionId)
      .then(() => {
        madeFor.delete(sessionId);
        const waiting = awaitingInput.get(sessionId);
        if (waiting !== undefined) waiting.linked = true;
        acknowledgeIfReady(sessionId);
        const key = spaceRailKey(spaceId);
        // Started beside a space: keep its full-screen or docked mode and leave the sidebar as it was.
        requestSpaceRailTab(sessionId, key, { maximize: fullScreen, keepSidebar: true });
      })
      // The session still runs; the space stays on its own page until a later visit to the
      // session links it again.
      .catch(() => {
        adopted.delete(pair);
        awaitingInput.delete(sessionId);
        setSpaceSessionStarting(spaceId, false);
        if (fullScreen) noteSpaceStartFailed(spaceId);
      })
  );
}

/**
 * Makes a session created to build `spaceId` the space's session, shown beside it. A link that
 * fails is tried again when the session next shows. Resolves once this try has ended.
 */
export function adoptSpaceBuildSession(spaceId: string, sessionId: string): Promise<void> {
  return adopt(spaceId, sessionId, false);
}

// The first message of a session made for a space was accepted, with `text`.
function onAccepted(sessionId: string, text: string | null): void {
  const waiting = awaitingInput.get(sessionId);
  if (waiting === undefined) return;
  waiting.accepted = text;
  acknowledgeIfReady(sessionId);
}

// Linked and its first message accepted: the requests that message carried were delivered.
function acknowledgeIfReady(sessionId: string): void {
  const waiting = awaitingInput.get(sessionId);
  if (waiting === undefined || !waiting.linked || waiting.accepted === undefined) return;
  awaitingInput.delete(sessionId);
  void acknowledgeStartedSpaceInput(waiting.spaceId, sessionId, waiting.accepted)
    .then(
      // Deliveries whose records failed are kept, and tried again when the session shows.
      (failed) => keepUnrecordedDeliveries(waiting.spaceId, sessionId, failed),
      () => undefined,
    )
    // Its requests are counted: the space's own actions show where they are from here.
    .finally(() => setSpaceSessionStarting(waiting.spaceId, false));
}

// A session this tab created: the space's when the create that made it was the space's.
function onCreated(
  sessionId: string,
  _firstMessage: string | null,
  _seq: number,
  attempt: number | null,
): void {
  if (attempt === null || !isStartedSessionId(sessionId)) return;
  const claim = attempts.get(attempt);
  if (claim === undefined) return;
  attempts.delete(attempt);
  void adopt(claim.spaceId, sessionId, claim.fullScreen);
}

export function useAdoptStartedSpaceSession(): void {
  const { pathname, search } = useLocation();
  const rebasePath = useRebasePath();
  const queryClient = useQueryClient();
  const replaceSearchParams = useReplaceSearchParams();
  const sessionPrefix = rebasePath("/c/");
  const enabled = useSpacesEnabled();
  useEffect(() => {
    // With the feature off, a `space_start` URL is left alone and nothing asks for spaces.
    if (!enabled) return;
    if (!listening) {
      listening = true;
      onSessionCreatedHere(onCreated);
      onSessionCreationAttempt(onAttempt);
      onFirstInputAccepted(onAccepted);
    }
    const params = new URLSearchParams(search);
    const marked = params.get(SPACE_START_PARAM);
    const sessionId = sessionIdFromPath(pathname, sessionPrefix);
    if (sessionId === null) {
      if (marked) beginSpaceStart(marked, queryClient);
      // Left New session without starting it: for another page, or a plain New session.
      else if (starting !== null) leaveSpaceStart(starting.spaceId, queryClient);
      return;
    }
    // The temporary ID while the session is created: Build was sent, and its attempt waits.
    if (!isStartedSessionId(sessionId)) return;
    if (marked) {
      params.delete(SPACE_START_PARAM);
      replaceSearchParams(params);
    }
    // Deliveries whose records failed earlier: try them again now the session shows.
    void recordUnrecordedDeliveries(sessionId);
    const made = madeFor.get(sessionId);
    if (made !== undefined) {
      // A link that failed earlier: try it again now the session shows.
      void adopt(made.spaceId, sessionId, made.fullScreen);
      return;
    }
    const spaceId = marked ?? starting?.spaceId ?? null;
    if (spaceId === null || adopted.has(`${spaceId}\n${sessionId}`)) return;
    // An existing session the viewer opened instead never got the space's requests. A sent
    // Build still waits for its own session.
    if (!creating(spaceId)) leaveSpaceStart(spaceId, queryClient);
    else if (starting?.spaceId === spaceId) starting = null;
  }, [enabled, pathname, queryClient, search, sessionPrefix, replaceSearchParams]);
}
