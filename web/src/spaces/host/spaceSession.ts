// Send action requests to the viewer's registered space session; use the ledger to resume
// delivery.

import { randomUUID } from "@/lib/randomUUID";
import { newSessionHoldsSpaceDraft } from "@/shell/landingDrafts";
import { sendUserMessage } from "@/lib/sessionsApi";
import { queueSpaceComposerQuote } from "@/lib/spaceComposerQuotes";
import {
  exitSpaceRailFullScreen,
  requestSpaceCreateSessionMenu,
  requestSpaceRailTab,
  SPACE_FULL_SCREEN_PARAM,
  setSpaceNewSessionTabMaximized,
  spaceFillsScreen,
} from "@/lib/spaceRailTabs";

import { openSpaceComposerDock, type SpaceSelectionRect } from "@/lib/spaceComposerDock";
import type { SpaceActionRequest, SpaceSelection } from "./spaceBridge";
import { BridgeError } from "./spaceBridge";
import { SPACE_SKILL_INSTRUCTION, spacePromptLabel } from "./spaceBuild";
import { composeSpaceContextPrompt, spaceBoardNewSessionUrl, spaceSessionUrl } from "./spacePages";
import type { Space } from "../api/spaceApi";
import {
  getHomeSpaceSession,
  getSpaceSession,
  linkSpaceToSession,
  onSpaceActionsMoving,
  recordSpaceActionDelivery,
  requestSpaceAction as queueSpaceAction,
  setSpaceSession,
} from "../api/spaceApi";

// A New session the viewer has not started within this long is not adopted as the space session.
const PENDING_TTL_MS = 30 * 60 * 1000;
// Spaces whose space session this page opened New session for, when, and the actions its
// prompt carries. In memory: the pane reaches the created session without a reload, and after one
// the next request starts again.
const pendingStarts = new Map<
  string,
  {
    at: number;
    actionIds: string[];
    messages: string[];
    onDelivered: { message: string; callback: (sessionId: string) => void }[];
  }
>();
const SESSION_ID = /^[A-Za-z0-9_-]{1,128}$/;

type SpaceInfo = Pick<Space, "id" | "name" | "permissions">;

/** Opens a page in this tab; takes an app path from `spacePages` (the router's `navigate`). */
export type SpaceNavigate = (url: string) => void;

const RAIL_KEY_PREFIX = "space:";

/** The space's tab in a session's side panel. */
export function spaceRailKey(appId: string): string {
  return `${RAIL_KEY_PREFIX}${appId}`;
}

export function spaceIdFromRailKey(key: string): string | null {
  return key.startsWith(RAIL_KEY_PREFIX) ? key.slice(RAIL_KEY_PREFIX.length) : null;
}

// Spaces whose space session is being created now: from the viewer's Create session until the
// session is linked and its first message counted, or the create fails. Requests wait for it, so
// the session isn't started twice and the space can show it is starting.
const STARTING_TIMEOUT_MS = 2 * 60 * 1000;
const startingSessions = new Map<string, ReturnType<typeof setTimeout>>();
const startingListeners = new Set<(appId: string, starting: boolean) => void>();

/** Marks the space's session as being created (`true`) or no longer (`false`). */
export function setSpaceSessionStarting(appId: string, starting: boolean): void {
  const timer = startingSessions.get(appId);
  if (starting === (timer !== undefined)) return;
  if (timer !== undefined) clearTimeout(timer);
  if (starting) {
    // A create that never reports back can't keep the space waiting.
    startingSessions.set(
      appId,
      setTimeout(() => setSpaceSessionStarting(appId, false), STARTING_TIMEOUT_MS),
    );
  } else {
    startingSessions.delete(appId);
  }
  for (const listener of [...startingListeners]) listener(appId, starting);
}

/** Whether the space's session is being created now. */
export function spaceSessionStarting(appId: string): boolean {
  return startingSessions.has(appId);
}

/** Calls `listener` as spaces' sessions start and finish starting. Returns an unsubscribe. */
export function onSpaceSessionStarting(
  listener: (appId: string, starting: boolean) => void,
): () => void {
  startingListeners.add(listener);
  return () => startingListeners.delete(listener);
}

type SessionSpacesListener = (sessionId: string, apps: Space[]) => void;
const sessionSpacesListeners = new Set<SessionSpacesListener>();

/** Tells the side panel's cache about a session's spaces after this module links one there. */
export function onSessionSpacesChanged(listener: SessionSpacesListener): () => void {
  sessionSpacesListeners.add(listener);
  return () => sessionSpacesListeners.delete(listener);
}

type SpaceShownForActionsListener = (appId: string, sessionId: string) => void;
const shownForActionsListeners = new Set<SpaceShownForActionsListener>();

/**
 * Tells when this module shows a space beside a session to take its actions, which can make
 * that session the viewer's space session.
 */
export function onSpaceShownForActions(listener: SpaceShownForActionsListener): () => void {
  shownForActionsListeners.add(listener);
  return () => shownForActionsListeners.delete(listener);
}

// The session each space's link last opened it beside, as the viewer's space session, in this
// tab. The next open goes there at once (see `openSpaceAtKnownSession`). An entry is replaced,
// never changed, so a check begun for one can tell whether it still stands.
const lastOpenedBeside = new Map<string, { sessionId: string }>();
// The requests that moved each space's actions to a session, from this module or any other
// caller: how many were sent, and how many are not answered yet.
const actionMoves = new Map<string, { sent: number; unanswered: number }>();

function movesOf(appId: string): { sent: number; unanswered: number } {
  let moves = actionMoves.get(appId);
  if (moves === undefined) {
    moves = { sent: 0, unanswered: 0 };
    actionMoves.set(appId, moves);
  }
  return moves;
}

// Another session is about to take the space's actions: the remembered one is forgotten
// before the request goes out, so a check still under way for it links nothing after this.
onSpaceActionsMoving((appId, sessionId) => {
  const moves = movesOf(appId);
  moves.sent += 1;
  moves.unanswered += 1;
  if (lastOpenedBeside.get(appId)?.sessionId !== sessionId) lastOpenedBeside.delete(appId);
  return () => {
    moves.unanswered -= 1;
  };
});

async function showSpaceInSession(
  appId: string,
  sessionId: string,
  options: { handlesActions?: boolean } = {},
): Promise<void> {
  const apps = await linkSpaceToSession(appId, sessionId, true, options);
  sessionSpacesListeners.forEach((listener) => listener(sessionId, apps));
  if (options.handlesActions !== false) {
    shownForActionsListeners.forEach((listener) => listener(appId, sessionId));
  }
}

/**
 * Opens the session with the space shown in its side panel. A session the space only points
 * to (`handlesActions: false`, such as one its page cites) shows it without taking its actions.
 */
export async function openSpaceInSession(
  appId: string,
  sessionId: string,
  navigate: SpaceNavigate,
  options: { handlesActions?: boolean } = {},
): Promise<void> {
  // The side panel lists only the spaces linked to the session, so link it first. A failed link
  // still opens the session; the space stays on its own page.
  await showSpaceInSession(appId, sessionId, options).catch(() => undefined);
  requestSpaceRailTab(sessionId, spaceRailKey(appId));
  navigate(spaceSessionUrl(sessionId));
}

interface SpaceOpenOptions {
  fullScreen?: boolean;
  /**
   * Whether the open is still wanted. Once it returns false the open changes nothing more: it
   * links nothing, picks no tab and moves no page, and resolves without an error.
   */
  wanted?: () => boolean;
}

// The session is remembered only when this open's own link is the one request that moved
// the space's actions from here until it is answered: any other, sent or still unanswered,
// may have made another session the space's, whichever the server applied last.
function settledMoveCount(appId: string): number | null {
  const moves = movesOf(appId);
  return moves.unanswered === 0 ? moves.sent : null;
}

/**
 * Opens the space with a session behind it: the viewer's space session, or New session when they
 * have none (or theirs is gone), which then gets the space once started. A viewer who can edit
 * starts it with the coordinator instructions in the composer. `fullScreen` controls whether the
 * space fills the screen or opens docked; the left sidebar is never changed.
 */
export async function openSpaceFullScreen(
  app: SpaceInfo,
  navigate: SpaceNavigate,
  options: SpaceOpenOptions = {},
): Promise<void> {
  const movesAtStart = settledMoveCount(app.id);
  const sessionId = app.permissions.publish
    ? await getSpaceSession(app.id).catch(() => null)
    : null;
  return openSpaceBeside(app, sessionId, navigate, options, movesAtStart);
}

/**
 * Opens the space beside `sessionId`, the space session the server named, or New session when
 * it named none or that session is gone. `movesAtStart` is taken before the server was asked.
 *
 * `stillWanted` is set when moving a viewer already shown another session: once the link is
 * answered, a false result leaves them where they are, and a failed link of any kind throws
 * rather than opening New session, so they stay there too.
 */
async function openSpaceBeside(
  app: SpaceInfo,
  sessionId: string | null,
  navigate: SpaceNavigate,
  { fullScreen = true, wanted = () => true }: SpaceOpenOptions,
  movesAtStart: number | null,
  stillWanted?: () => boolean,
): Promise<void> {
  if (!wanted()) return;
  const moves = movesOf(app.id);
  if (sessionId !== null) {
    try {
      await showSpaceInSession(app.id, sessionId);
      if (!wanted() || (stillWanted !== undefined && !stillWanted())) return;
      requestSpaceRailTab(sessionId, spaceRailKey(app.id), { maximize: fullScreen });
      navigate(spaceSessionUrl(sessionId));
      if (movesAtStart !== null && moves.sent === movesAtStart + 1) {
        lastOpenedBeside.set(app.id, { sessionId });
      } else {
        lastOpenedBeside.delete(app.id);
      }
      return;
    } catch (error) {
      if (!wanted()) return;
      if (stillWanted !== undefined || !sessionGone(error)) {
        throw error;
      }
    }
  }
  lastOpenedBeside.delete(app.id);
  if (app.permissions.publish) {
    markPending(app.id);
  }
  setSpaceNewSessionTabMaximized(fullScreen);
  navigate(
    spaceBoardNewSessionUrl(app.id, app.permissions.publish ? composeSpaceSessionPrompt(app) : "", {
      fullScreen,
    }),
  );
}

/** The session this tab's link last opened the space beside as the viewer's space session. */
export function knownSpaceSession(appId: string): string | null {
  return lastOpenedBeside.get(appId)?.sessionId ?? null;
}

/**
 * Opens the space beside `sessionId` at once, for a caller that knows the session exists and
 * shows the space. The server is asked before linking. If it names another session, or none,
 * the viewer is opened there as `openSpaceFullScreen` would, unless they have moved on
 * meanwhile. A failure leaves them where they were sent. Resolves once the server has been
 * asked and any link or move made.
 */
export function openSpaceAtKnownSession(
  app: SpaceInfo,
  sessionId: string,
  navigate: SpaceNavigate,
  { fullScreen = true, wanted }: SpaceOpenOptions = {},
): Promise<void> {
  if (wanted !== undefined && !wanted()) return Promise.resolve();
  const remembered = lastOpenedBeside.get(app.id);
  const movesAtStart = settledMoveCount(app.id);
  requestSpaceRailTab(sessionId, spaceRailKey(app.id), { maximize: fullScreen });
  navigate(spaceSessionUrl(sessionId));
  // History moves as `navigate` returns, so this is the page the viewer was sent to. Showing
  // this space full screen there rewrites only the query; showing another space is moving on.
  const openedPath = window.location.pathname;
  const onOpenedPage = () => {
    const shown = new URLSearchParams(window.location.search).get(SPACE_FULL_SCREEN_PARAM);
    return window.location.pathname === openedPath && (shown === null || shown === app.id);
  };
  // The space is usable while the server is asked. If it was opened or shown elsewhere
  // meanwhile, that is where it stands now, and this answer changes nothing.
  const stillStands = () =>
    remembered?.sessionId === sessionId && lastOpenedBeside.get(app.id) === remembered;
  return getSpaceSession(app.id)
    .then((sessionNow) => {
      if (
        !stillStands() ||
        movesAtStart === null ||
        settledMoveCount(app.id) !== movesAtStart ||
        (wanted !== undefined && !wanted())
      )
        return undefined;
      if (sessionNow === sessionId) return showSpaceInSession(app.id, sessionId);
      lastOpenedBeside.delete(app.id);
      if (!onOpenedPage()) return undefined;
      // This answer is used as is: asking again could fail and send the viewer to New session.
      return openSpaceBeside(
        app,
        sessionNow,
        navigate,
        { fullScreen, wanted },
        movesAtStart,
        onOpenedPage,
      );
    })
    .catch(() => {
      if (stillStands()) lastOpenedBeside.delete(app.id);
    });
}

/**
 * The note that makes a new session the space's coordinator, before its first request. How to
 * coordinate is in the `space` skill, so the note stays short.
 */
export function composeSpaceSessionPrompt(app: Pick<Space, "id" | "name">): string {
  return [
    SPACE_SKILL_INSTRUCTION,
    `This is my space session for ${spacePromptLabel(app)}: I'll send its actions and change requests here.`,
    "Start with any actions already queued in its ledger.",
  ].join(" ");
}

/** The message that hands one ledger entry to the space session. */
export function spaceActionMessage(entry: {
  id: string;
  action: string;
  params: Record<string, unknown>;
}): string {
  return `Space action\n${JSON.stringify({ action_id: entry.id, action: entry.action, params: entry.params })}`;
}

/** Forgets every session this tab was about to start for a space, and kept deliveries; for tests. */
export function forgetSpaceSessionStarts(): void {
  pendingStarts.clear();
  unrecordedDeliveries.clear();
  for (const timer of startingSessions.values()) clearTimeout(timer);
  startingSessions.clear();
  lastOpenedBeside.clear();
  actionMoves.clear();
}

/** Remembers that this tab opened New session for the space's session, so it is adopted once started. */
export function markSpaceSessionPending(appId: string): void {
  markPending(appId);
}

function markPending(appId: string, actionId?: string, message?: string): void {
  pendingStarts.set(appId, {
    at: Date.now(),
    actionIds: actionId ? [actionId] : [],
    messages: message ? [message] : [],
    onDelivered: [],
  });
}

/**
 * Adds a request to the session the viewer is about to start for the space, so requests made
 * before it starts all go in its first message; returns that message's requests.
 */
function addPendingRequest(
  appId: string,
  message: string,
  actionId?: string,
  onDelivered?: (sessionId: string) => void,
): string[] {
  const current = pendingStarts.get(appId);
  const fresh = current !== undefined && Date.now() - current.at <= PENDING_TTL_MS;
  const actionIds = fresh ? current.actionIds : [];
  const messages = fresh ? current.messages : [];
  const delivered = fresh ? current.onDelivered : [];
  pendingStarts.set(appId, {
    at: Date.now(),
    actionIds: actionId && !actionIds.includes(actionId) ? [...actionIds, actionId] : actionIds,
    messages: messages.includes(message) ? messages : [...messages, message],
    onDelivered: onDelivered ? [...delivered, { message, callback: onDelivered }] : delivered,
  });
  return pendingStarts.get(appId)?.messages ?? [message];
}

/** A session's input policy refused the message: the agent never got it. */
class DeliveryRefused extends Error {}

async function deliverMessage(
  appId: string,
  sessionId: string,
  message: string,
  actionId?: string,
): Promise<void> {
  const result = await sendUserMessage(sessionId, message);
  // A refused message is answered like an accepted one, with `denied` set.
  if (result?.denied) throw new DeliveryRefused("A policy in that session refused the request.");
  if (actionId) {
    // The message reached the session, so it isn't sent again; a record that still fails is
    // kept and tried again instead.
    const failed = await recordSpaceDeliveries(appId, sessionId, [actionId]);
    keepUnrecordedDeliveries(appId, sessionId, failed);
  }
}

/**
 * A request that failed on its way to a session. `notSent` when it is known not to have
 * reached it: refused, or answered with a 4xx before it was taken. Otherwise (no answer, a
 * 5xx) the session may have it and act on it.
 */
export class DeliveryFailed extends BridgeError {
  readonly notSent: boolean;
  constructor(code: BridgeError["code"], message: string, notSent: boolean) {
    super(code, message);
    this.notSent = notSent;
  }
}

/** Whether a failed `openSpaceSession` may still have got its message to the session. */
export function mayHaveBeenDelivered(error: unknown): boolean {
  return !(error instanceof DeliveryFailed && error.notSent);
}

function deliveryError(target: string, error: unknown): DeliveryFailed {
  if (error instanceof DeliveryRefused) {
    return new DeliveryFailed("PERMISSION_DENIED", error.message, true);
  }
  const status = (error as { status?: unknown })?.status;
  const notSent = typeof status === "number" && status >= 400 && status < 500;
  const detail = error instanceof Error ? error.message : String(error);
  return new DeliveryFailed(
    "UNAVAILABLE",
    `${target} ${notSent ? "did not get" : "may not have got"} the request: ${detail}`,
    notSent,
  );
}

// Deliveries a session got whose records failed, by session, then space: their messages are
// not sent again, only their records are tried again.
const unrecordedDeliveries = new Map<string, Map<string, Set<string>>>();

/** Keeps `actionIds`, delivered to `sessionId` but not recorded, to record them later. */
export function keepUnrecordedDeliveries(
  appId: string,
  sessionId: string,
  actionIds: readonly string[],
): void {
  if (actionIds.length === 0) return;
  const bySpace = unrecordedDeliveries.get(sessionId) ?? new Map<string, Set<string>>();
  const kept = bySpace.get(appId) ?? new Set<string>();
  actionIds.forEach((actionId) => kept.add(actionId));
  bySpace.set(appId, kept);
  unrecordedDeliveries.set(sessionId, bySpace);
}

/** Tries again to record the deliveries kept for `sessionId`; ones still failing stay kept. */
export async function recordUnrecordedDeliveries(sessionId: string): Promise<void> {
  const bySpace = unrecordedDeliveries.get(sessionId);
  if (bySpace === undefined) return;
  unrecordedDeliveries.delete(sessionId);
  await Promise.all(
    [...bySpace].map(async ([appId, kept]) => {
      const actionIds = [...kept];
      const failed = await recordSpaceDeliveries(appId, sessionId, actionIds).catch(
        () => actionIds,
      );
      keepUnrecordedDeliveries(appId, sessionId, failed);
    }),
  );
}

/** The session that got `actionId`'s request although its delivery isn't recorded, if any. */
function unrecordedSession(appId: string, actionId: string): string | null {
  for (const [sessionId, bySpace] of unrecordedDeliveries) {
    if (bySpace.get(appId)?.has(actionId)) return sessionId;
  }
  return null;
}

/** Forgets the kept deliveries; for tests. */
export function forgetUnrecordedDeliveries(): void {
  unrecordedDeliveries.clear();
}

const RECORD_ATTEMPTS = 3;
const RECORD_RETRY_MS = 500;

/**
 * Records `actionIds` as delivered to `sessionId`, trying each a few times. Returns the ones
 * still not recorded, for the caller to try again later: the session has their requests, so
 * sending them again would repeat the work.
 */
export async function recordSpaceDeliveries(
  appId: string,
  sessionId: string,
  actionIds: readonly string[],
): Promise<string[]> {
  const recorded = await Promise.all(
    actionIds.map((actionId) => recordWithRetries(appId, actionId, sessionId, 0)),
  );
  return actionIds.filter((_actionId, index) => !recorded[index]);
}

async function recordWithRetries(
  appId: string,
  actionId: string,
  sessionId: string,
  attempt: number,
): Promise<boolean> {
  try {
    await recordSpaceActionDelivery(appId, actionId, sessionId);
    return true;
  } catch {
    if (attempt + 1 >= RECORD_ATTEMPTS) return false;
    await new Promise<void>((resolve) => {
      setTimeout(resolve, RECORD_RETRY_MS * 2 ** attempt);
    });
    return recordWithRetries(appId, actionId, sessionId, attempt + 1);
  }
}

/** Links a newly created session to the space; delivery acknowledgement is separate. */
export async function adoptStartedSpaceSession(appId: string, sessionId: string): Promise<boolean> {
  if (!isStartedSessionId(sessionId)) {
    return false; // A temporary ID while the session is created.
  }
  await showSpaceInSession(appId, sessionId);
  return true;
}

/**
 * Acknowledges only the requests carried by this session's accepted first input. Keeps other
 * requests queued; returns failed delivery IDs for retry.
 */
export async function acknowledgeStartedSpaceInput(
  appId: string,
  sessionId: string,
  acceptedText: string | null,
): Promise<string[]> {
  const started = pendingStarts.get(appId);
  if (started === undefined || Date.now() - started.at > PENDING_TTL_MS) return [];
  const carried = (message: string) => acceptedText !== null && acceptedText.includes(message);
  const actionMessage = (actionId: string) =>
    started.messages.find((message) => message.includes(`"action_id":${JSON.stringify(actionId)}`));
  const sent = started.actionIds.filter((actionId) => {
    const message = actionMessage(actionId);
    return message !== undefined && carried(message);
  });
  const left = {
    at: started.at,
    actionIds: started.actionIds.filter((actionId) => !sent.includes(actionId)),
    messages: started.messages.filter((message) => !carried(message)),
    onDelivered: started.onDelivered.filter(({ message }) => !carried(message)),
  };
  if (left.messages.length > 0) pendingStarts.set(appId, left);
  else pendingStarts.delete(appId);
  const failed = await recordSpaceDeliveries(appId, sessionId, sent);
  for (const { message, callback } of started.onDelivered) {
    if (carried(message)) callback(sessionId);
  }
  return failed;
}

/** Whether `sessionId` is a created session's ID, not the temporary one New session shows first. */
export function isStartedSessionId(sessionId: string): boolean {
  return SESSION_ID.test(sessionId);
}

function sessionGone(error: unknown): boolean {
  const status = (error as { status?: unknown })?.status;
  return status === 404 || status === 403 || status === 410;
}

/**
 * Delivers `message` to the session the space is shown beside (`railSessionId`), or else to the
 * viewer's space session, then opens that session with `reveal`. An action requested beside a
 * session that isn't the viewer's space session (one the space only cites) still goes to the
 * space session, without leaving the page. Opens New session with the
 * coordinator instructions followed by `message` when the viewer has no space session yet (or
 * theirs is gone): they have to start it there.
 */
export async function openSpaceSession(
  app: SpaceInfo,
  message: string,
  navigate: SpaceNavigate,
  {
    deliver,
    actionId,
    reveal = true,
    railSessionId,
    homeProjectId,
    onDelivered,
    signal,
  }: {
    deliver: boolean;
    actionId?: string;
    reveal?: boolean;
    railSessionId?: string;
    /**
     * The Factory project whose Home tab shows the space, when the action comes from there. The
     * project's router session takes the action when the server routes it there, which also
     * makes it the viewer's space session; otherwise the viewer's space session takes it.
     */
    homeProjectId?: string;
    /**
     * Cancels a call whose message hasn't left: checked after each lookup, before anything is
     * sent, queued as pending or navigated to.
     */
    signal?: AbortSignal;
    /**
     * For a request left in New session (`"starting"`): called once the session started there
     * got it in its first message. Never called when New session is left, or its prompt sent
     * without the request.
     */
    onDelivered?: (sessionId: string) => void;
  },
): Promise<"sent" | "starting"> {
  const stopIfCancelled = (): void => {
    if (signal?.aborted) throw new BridgeError("CANCELLED", "The call was cancelled.");
  };
  // Only the viewer's space session gets an action; a failed lookup sends nothing.
  let target = railSessionId;
  let show = reveal;
  let registered: string | null | undefined;
  if (
    railSessionId === undefined &&
    homeProjectId !== undefined &&
    deliver &&
    actionId !== undefined
  ) {
    const routed = await homeRouterSession(app.id, homeProjectId, signal);
    if (routed !== undefined) {
      registered = routed.sessionId;
    }
  }
  if (target !== undefined && deliver && actionId !== undefined) {
    try {
      registered = await getSpaceSession(app.id);
    } catch (error) {
      throw new DeliveryFailed(
        "UNAVAILABLE",
        `Couldn't find your space session: ${error instanceof Error ? error.message : String(error)}`,
        true,
      );
    }
    if (registered !== target) {
      target = undefined;
      show = false;
    }
  }
  stopIfCancelled();
  if (target !== undefined) {
    if (deliver) {
      try {
        await deliverMessage(app.id, target, message, actionId);
      } catch (error) {
        throw deliveryError("This session", error);
      }
    }
    return "sent";
  }
  const sessionId = registered !== undefined ? registered : await getSpaceSession(app.id);
  stopIfCancelled();
  if (sessionId !== null) {
    try {
      if (deliver) {
        await deliverMessage(app.id, sessionId, message, actionId);
      }
      if (show) {
        await openSpaceInSession(app.id, sessionId, navigate);
      }
      return "sent";
    } catch (error) {
      if (!sessionGone(error)) {
        throw deliveryError("Your space session", error);
      }
    }
  }
  const requests = addPendingRequest(app.id, message, actionId, onDelivered);
  const prompt = [composeSpaceSessionPrompt(app), ...requests].join("\n\n");
  if (spaceFillsScreen(app.id)) {
    // The space stays full screen: New session's composer holds the requests, and the Create
    // session menu beside the space starts it there.
    navigate(spaceBoardNewSessionUrl(app.id, prompt, { fullScreen: true }));
    requestSpaceCreateSessionMenu();
    return "starting";
  }
  // New session's composer holds the request; its link leaves a docked space beside it.
  navigate(spaceBoardNewSessionUrl(app.id, prompt));
  return "starting";
}

/**
 * The Home space's router session, registered as the viewer's space session so the action can be
 * delivered to it; `undefined` when the project doesn't route the space there, or the lookup or
 * registration fails. Undefined leaves the action to the viewer's own space session, as before.
 */
async function homeRouterSession(
  appId: string,
  projectId: string,
  signal?: AbortSignal,
): Promise<{ sessionId: string | null } | undefined> {
  let found: { home: string | null; registered: string | null };
  try {
    found = await getHomeSpaceSession(appId, projectId, signal);
  } catch {
    return undefined;
  }
  if (found.home === null) {
    // No Home route: the viewer's own registration, which the lookup returned, is the answer.
    return { sessionId: found.registered };
  }
  if (found.registered === found.home) {
    // Already registered: the lookup checked it, so nothing is written.
    return { sessionId: found.home };
  }
  if (signal?.aborted) {
    throw new BridgeError("CANCELLED", "The call was cancelled.");
  }
  try {
    await setSpaceSession(appId, found.home);
  } catch {
    return undefined;
  }
  return { sessionId: found.home };
}

/** Queues an action requested by the space and hands it to the viewer's space session. */
export async function requestSpaceAction(
  app: SpaceInfo,
  request: SpaceActionRequest,
  navigate: SpaceNavigate,
  railSessionId?: string,
  signal?: AbortSignal,
  homeProjectId?: string,
): Promise<Record<string, unknown>> {
  if (!app.permissions.publish) {
    throw new BridgeError(
      "PERMISSION_DENIED",
      "Running actions on this space needs Can edit space access.",
    );
  }
  // The session being created carries the requests made before Create session; another one
  // now would miss it, and ask for a second session.
  if (spaceSessionStarting(app.id)) {
    throw new BridgeError("UNAVAILABLE", "Your space session is starting. Try again once it has.");
  }
  // Server refusals (an undeclared action, params that do not match) reach the frame with their code.
  // The caller's key makes a retry (after a timeout, say) the same request, answered from the
  // first one even once it finished.
  const entry = await queueSpaceAction(app.id, {
    ...request,
    operationId: request.operationId ?? randomUUID(),
  });
  if (entry.delivered) {
    // The same request is still open in a session (or this is a retry of one that reached it),
    // so nothing is sent again.
    return { actionId: entry.id, delivery: entry.merged ? "merged" : "sent" };
  }
  const gotIt = unrecordedSession(app.id, entry.id);
  if (gotIt !== null) {
    // A session already got this request but its delivery wasn't recorded: record it, and
    // don't send the message again.
    await recordUnrecordedDeliveries(gotIt);
    return { actionId: entry.id, delivery: entry.merged ? "merged" : "sent" };
  }
  // Cancelled before its message left: it stays queued, and asking again with its key sends it.
  if (signal?.aborted) throw new BridgeError("CANCELLED", "The call was cancelled.");
  // A new entry, or an open one that never reached a session (for example its New session was
  // abandoned): send its message, so the session that starts or gets it can carry it out.
  // The session works without the viewer watching; the page marks where it can be opened instead.
  const delivery = await openSpaceSession(app, spaceActionMessage(entry), navigate, {
    deliver: true,
    actionId: entry.id,
    reveal: false,
    railSessionId,
    homeProjectId,
    signal,
  });
  return { actionId: entry.id, delivery };
}

/**
 * The quote a selection in the space becomes: the selected text, then where it is, so the agent
 * can find the exact record (`ref`) and tell repeated text apart (`occurrence`).
 */
export function spaceSelectionQuote(
  app: Pick<Space, "id" | "name">,
  selection: SpaceSelection,
): string {
  const where = [`space_id ${app.id}`];
  if (selection.ref) {
    where.push(`ref ${selection.ref}`);
  }
  if (selection.occurrence > 1) {
    where.push(`occurrence ${selection.occurrence}`);
  }
  const subject = selection.label
    ? `${selection.label} in ${JSON.stringify(app.name)}`
    : JSON.stringify(app.name);
  return `${selection.text}\n— ${subject} (${where.join(", ")})`;
}

/**
 * Reply or Ask in side chat for a selection in the space: adds the quote to the composer of the
 * session the space is shown beside, or else of the viewer's space session, which then opens.
 * Without a space session, New session opens with the quote in its prompt; viewers who cannot
 * edit get a plain New session.
 */
export async function quoteInSpaceSession(
  app: SpaceInfo,
  kind: "reply" | "side_chat",
  quote: string,
  navigate: SpaceNavigate,
  railSessionId?: string,
  /** Where the selection was, so the session's composer can open next to it. */
  anchor: SpaceSelectionRect | null = null,
  {
    replyInPlace = false,
    wanted = () => true,
  }: {
    /**
     * The page shows the space outside a session (a project's Home): a Reply keeps the page and
     * opens the space session's composer over the space.
     */
    replyInPlace?: boolean;
    /** Whether that page still shows the space; once it doesn't, the Reply opens nothing. */
    wanted?: () => boolean;
  } = {},
): Promise<void> {
  if (railSessionId !== undefined) {
    queueSpaceComposerQuote(railSessionId, kind, quote);
    if (kind === "reply" && spaceFillsScreen(app.id)) {
      // The space stays full screen: the session's composer opens next to the selection.
      openSpaceComposerDock(railSessionId, app.id, anchor);
      return;
    }
    // The quote goes to the composer, which the space hides while it fills the screen.
    exitSpaceRailFullScreen(railSessionId);
    return;
  }
  const sessionId = app.permissions.publish ? await getSpaceSession(app.id) : null;
  if (sessionId !== null && kind === "reply" && replyInPlace) {
    if (!wanted()) return;
    // The quote is for the composer this page opens, not the session page's.
    queueSpaceComposerQuote(sessionId, kind, quote, "session_panel");
    openSpaceComposerDock(sessionId, app.id, anchor);
    // The session shows the space too, as a Reply from its own page leaves it; sending doesn't
    // wait for that link.
    void showSpaceInSession(app.id, sessionId).catch(() => undefined);
    return;
  }
  if (sessionId !== null) {
    queueSpaceComposerQuote(sessionId, kind, quote);
    if (kind === "reply") {
      // From the space's own page: it opens full screen beside its space session, with that
      // session's composer next to where the selection was.
      // Only once the space is linked there: a failed link shows the session without it, and a
      // dock left waiting would open later by itself.
      const linked = await showSpaceInSession(app.id, sessionId).then(
        () => true,
        () => false,
      );
      if (linked) {
        openSpaceComposerDock(sessionId, app.id, anchor);
        requestSpaceRailTab(sessionId, spaceRailKey(app.id), { maximize: true });
      }
      navigate(spaceSessionUrl(sessionId));
      return;
    }
    await openSpaceInSession(app.id, sessionId, navigate);
    return;
  }
  const quoted = quote
    .split("\n")
    .map((line) => `> ${line}`)
    .join("\n");
  if (app.permissions.publish) {
    // New session may already hold this space's start message, as the viewer edited it: the
    // quote goes after that text, so a quote they removed doesn't come back. A fresh composer,
    // or one holding a draft from elsewhere, gets the start message with this quote.
    const continuing = newSessionHoldsSpaceDraft(app.id);
    addPendingRequest(app.id, quoted);
    const prompt = `${composeSpaceSessionPrompt(app)}\n\n${quoted}\n\n`;
    const append = continuing ? `${quoted}\n\n` : undefined;
    if (kind === "reply" && spaceFillsScreen(app.id)) {
      // The space stays full screen; the Create session menu beside it shows the message.
      navigate(spaceBoardNewSessionUrl(app.id, prompt, { fullScreen: true, append }));
      // Once added to the viewer's own text, the menu shows that whole draft instead.
      requestSpaceCreateSessionMenu(
        continuing ? null : { prompt, spaceId: app.id, spaceName: app.name, fromSelection: true },
      );
      return;
    }
    navigate(spaceBoardNewSessionUrl(app.id, prompt, { append }));
    return;
  }
  navigate(spaceBoardNewSessionUrl(app.id, composeSpaceContextPrompt(`${quoted}\n\n`, app)));
}
