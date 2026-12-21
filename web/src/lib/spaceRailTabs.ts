// Requests to show a space in a session's side panel, and whether the space beside New session
// fills the screen. Space code that runs outside the panel (a space link, a pinned row, a quote
// sent to the composer) asks here; the session's panel takes the request once it shows.
import { create } from "zustand";

import {
  type SessionSpaceFullScreen,
  type SpaceFullScreenModes,
  SPACE_FULL_SCREEN_STORAGE_KEY,
  emptySpaceFullScreenModes,
  MAX_REMEMBERED_SESSION_SPACES,
  MAX_REMEMBERED_SPACES,
  readSpaceFullScreenModes,
  rememberMostRecent,
  sessionSpaceKey,
  writeSpaceFullScreenModes,
} from "./spaceFullScreenPreferences";

export interface SpaceRailRequest {
  conversationId: string;
  /** The side panel tab, for example `space:<id>`. */
  key: string;
  /** `true` enters full screen, `false` explicitly docks, `undefined` preserves current mode. */
  maximize?: boolean;
}

interface SpaceRailState {
  requested: SpaceRailRequest | null;
  /** A request to take a session's space tab out of full screen. */
  exitFullScreen: { conversationId: string } | null;
  /** Whether the space beside New session fills the screen. */
  newSessionMaximized: boolean;
  /** The space filling the screen now, in a session's side panel or beside New session. */
  fullScreenSpaceId: string | null;
  /** The viewer's last desktop full-screen choice per space, remembered in this browser. */
  fullScreenBySpace: Map<string, boolean>;
  /** Each session's own desktop full-screen choice per space; absent means docked. */
  fullScreenBySessionSpace: Map<string, SessionSpaceFullScreen>;
  /** The space the page's own side panel shows as its selected tab, on a desktop. */
  shownSpaceId: string | null;
  /** Opens the Create session menu once it mounts, before a session exists. */
  createSessionMenuRequested: boolean;
  /** Opens a session's Open session menu once it mounts, for a control shown only there. */
  sessionMenuRequested: string | null;
  /**
   * Text space code put in New session's composer for that menu's Create session to send,
   * with the space it came from. Full screen hides the composer, so the menu shows it for the
   * viewer to read first.
   */
  createSessionReview: SpacePromptReview | null;
  /**
   * The space whose Create session menu is showing {@link createSessionReview} now. New
   * session leaves out its own copy of the draft only for that menu, so switching to another
   * space can't hide a message the first one wrote.
   */
  createSessionReviewShownFor: string | null;
  /**
   * How many times a frame of each space has connected, and how many sessions started beside
   * each full screen space failed to show it. The space beside New session covers the session
   * it started until that session's own frame connects, or its start fails.
   */
  frameConnections: Record<string, number>;
  failedStarts: Record<string, number>;
  /**
   * A space a session's URL names to fill the screen that the session's panel can't show (it
   * isn't linked there, or spaces are off): the session shows instead.
   */
  fullScreenUnavailable: { conversationId: string; spaceId: string } | null;
  /**
   * The session a full screen space still covers while the session it started takes over:
   * after the move to the new session's page and before the session shows the space itself.
   */
  handoffCover: string | null;
  /** How many times a frame of each space missed its connection deadline. */
  frameTimeouts: Record<string, number>;
  /**
   * A space opened from a link in this tab, until its frame connects beside the session or the
   * open fails. Until then the page shows the opening screen, not the session it moves to.
   */
  opening: SpaceOpening | null;
}

/** A space whose link was opened in this tab; see `opening`. */
export interface SpaceOpening {
  spaceId: string;
  /** The space's name, once it is known. */
  name: string | null;
  /** The space's frame connections, failed starts and frame timeouts when the open began. */
  connections: number;
  failures: number;
  timeouts: number;
}

/** A message space code wrote for a new session, and the space it came from. */
export interface SpacePromptReview {
  prompt: string;
  spaceId: string;
  spaceName: string;
  /** Omnigent built it from the viewer's selections (Reply), rather than space code writing it. */
  fromSelection?: boolean;
}

const initialModes = readSpaceFullScreenModes() ?? emptySpaceFullScreenModes();

export const useSpaceRailRequest = create<SpaceRailState>(() => ({
  requested: null,
  exitFullScreen: null,
  newSessionMaximized: false,
  fullScreenSpaceId: null,
  fullScreenBySpace: initialModes.spaces,
  fullScreenBySessionSpace: initialModes.sessionSpaces,
  shownSpaceId: null,
  createSessionMenuRequested: false,
  sessionMenuRequested: null,
  createSessionReview: null,
  createSessionReviewShownFor: null,
  frameConnections: {},
  failedStarts: {},
  frameTimeouts: {},
  fullScreenUnavailable: null,
  handoffCover: null,
  opening: null,
}));

/**
 * The query parameter naming the space that fills the screen, on a session's page or New
 * session's. It makes the view a link: reloading, sharing or going Forward to it opens the space
 * full screen again.
 */
export const SPACE_FULL_SCREEN_PARAM = "space";

/** `path` with `spaceId` filling the screen, keeping its other query parameters. */
export function withSpaceFullScreen(path: string, spaceId: string): string {
  const hashAt = path.indexOf("#");
  const hash = hashAt < 0 ? "" : path.slice(hashAt);
  const withoutHash = hashAt < 0 ? path : path.slice(0, hashAt);
  const queryAt = withoutHash.indexOf("?");
  const pathname = queryAt < 0 ? withoutHash : withoutHash.slice(0, queryAt);
  const params = new URLSearchParams(queryAt < 0 ? "" : withoutHash.slice(queryAt + 1));
  params.set(SPACE_FULL_SCREEN_PARAM, spaceId);
  return `${pathname}?${params.toString()}${hash}`;
}

/** Tells the sidebar which space fills the screen, or that none does. */
export function setFullScreenSpace(spaceId: string | null): void {
  if (useSpaceRailRequest.getState().fullScreenSpaceId !== spaceId)
    useSpaceRailRequest.setState({ fullScreenSpaceId: spaceId });
}

type ModesChange = (modes: SpaceFullScreenModes) => SpaceFullScreenModes;

/**
 * This tab's changes that storage has not accepted, in order. They are replayed over what storage
 * holds, so a refused write isn't lost by the next change.
 */
let unsavedChanges: ModesChange[] = [];
// The last save this tab queued, so a test can wait for it.
let queuedSaves: Promise<void> = Promise.resolve();

function replayUnsavedChanges(base: SpaceFullScreenModes): SpaceFullScreenModes {
  return unsavedChanges.reduce((modes, unsaved) => unsaved(modes), base);
}

function currentModes(): SpaceFullScreenModes {
  const state = useSpaceRailRequest.getState();
  return { spaces: state.fullScreenBySpace, sessionSpaces: state.fullScreenBySessionSpace };
}

function setModes(modes: SpaceFullScreenModes): void {
  useSpaceRailRequest.setState({
    fullScreenBySpace: modes.spaces,
    fullScreenBySessionSpace: modes.sessionSpaces,
  });
}

/**
 * Writes this tab's unsaved changes over what storage holds now, so another tab's write since this
 * tab last looked is kept. If storage can't be read, this tab's own copy is the record.
 */
function writeUnsavedChanges(): void {
  const pending = unsavedChanges.length;
  if (pending === 0) return;
  const stored = readSpaceFullScreenModes();
  const modes = stored === null ? currentModes() : replayUnsavedChanges(stored);
  // Storage already holds every change: nothing to write.
  if (modes === stored || writeSpaceFullScreenModes(modes)) {
    unsavedChanges = unsavedChanges.slice(pending);
  }
  setModes(modes);
}

/**
 * Saves the unsaved changes. Where the browser has Web Locks, the read and the write run under the
 * storage lock, so no other tab's write lands between them; elsewhere they run at once.
 */
function saveUnsavedChanges(): void {
  const locks = typeof navigator === "undefined" ? undefined : navigator.locks;
  if (locks === undefined || locks === null) {
    writeUnsavedChanges();
    return;
  }
  queuedSaves = queuedSaves
    .then(() => locks.request(SPACE_FULL_SCREEN_STORAGE_KEY, writeUnsavedChanges))
    .then(
      () => undefined,
      () => undefined,
    );
}

/** Applies one change to this tab's remembered modes now, and saves it. */
function changeRememberedModes(change: ModesChange): void {
  const base = currentModes();
  const next = change(base);
  // A choice this tab's copy already holds is still saved: another tab may have stored a
  // different one that this tab hasn't heard about yet.
  if (next !== base) setModes(next);
  unsavedChanges = [...unsavedChanges, change];
  saveUnsavedChanges();
}

/** Resolves once the saves this tab has queued have run. For tests. */
export function whenRememberedModesSaved(): Promise<void> {
  return queuedSaves;
}

function withSpaceMode(
  modes: SpaceFullScreenModes,
  spaceId: string,
  fullScreen: boolean,
): SpaceFullScreenModes {
  if (modes.spaces.get(spaceId) === fullScreen) return modes;
  return {
    ...modes,
    spaces: rememberMostRecent(modes.spaces, spaceId, fullScreen, MAX_REMEMBERED_SPACES),
  };
}

function withSessionSpaceMode(
  modes: SpaceFullScreenModes,
  sessionId: string,
  spaceId: string,
  fullScreen: boolean,
): SpaceFullScreenModes {
  const key = sessionSpaceKey(sessionId, spaceId);
  if (modes.sessionSpaces.get(key)?.fullScreen === fullScreen) return modes;
  return {
    ...modes,
    sessionSpaces: rememberMostRecent(
      modes.sessionSpaces,
      key,
      { sessionId, spaceId, fullScreen },
      MAX_REMEMBERED_SESSION_SPACES,
    ),
  };
}

/** Records the space-wide mode and this session's panel mode for `spaceId`. */
export function rememberSpaceFullScreenInSession(
  sessionId: string,
  spaceId: string,
  fullScreen: boolean,
): void {
  changeRememberedModes((modes) =>
    withSessionSpaceMode(withSpaceMode(modes, spaceId, fullScreen), sessionId, spaceId, fullScreen),
  );
}

/** Remembers the viewer's choice for `spaceId` on its own, leaving every session's mode alone. */
export function rememberSpaceFullScreen(spaceId: string, fullScreen: boolean): void {
  changeRememberedModes((modes) => withSpaceMode(modes, spaceId, fullScreen));
}

if (typeof window !== "undefined") {
  // Another tab's write arrives as a `storage` event; a null key means the store was cleared.
  window.addEventListener("storage", (event) => {
    try {
      if (event.storageArea !== null && event.storageArea !== window.localStorage) return;
    } catch {
      // Unreadable storage: the read below keeps this tab's copy.
    }
    if (event.key !== null && event.key !== SPACE_FULL_SCREEN_STORAGE_KEY) return;
    const stored = readSpaceFullScreenModes();
    if (stored === null) return;
    setModes(replayUnsavedChanges(stored));
  });
}

/** Whether opening `spaceId` from the Spaces menu or a space link fills the screen (default true). */
export function spaceOpensFullScreen(spaceId: string): boolean {
  return useSpaceRailRequest.getState().fullScreenBySpace.get(spaceId) ?? true;
}

/** Whether `spaceId` fills the screen in `sessionId`'s panel when it opens (default docked). */
export function sessionSpaceOpensFullScreen(sessionId: string, spaceId: string): boolean {
  const mode = useSpaceRailRequest
    .getState()
    .fullScreenBySessionSpace.get(sessionSpaceKey(sessionId, spaceId));
  return mode?.fullScreen ?? false;
}

/** Records the space the page's own side panel shows, or null when none is shown. */
export function setShownSpaceId(spaceId: string | null): void {
  if (useSpaceRailRequest.getState().shownSpaceId !== spaceId)
    useSpaceRailRequest.setState({ shownSpaceId: spaceId });
}

/**
 * Shows the tab `key` in the side panel of `conversationId`, opening the panel. `maximize: true`
 * enters full screen, `maximize: false` explicitly docks, and omitting `maximize` preserves the
 * panel's current state. Full screen never changes the left sidebar.
 */
export function requestSpaceRailTab(
  conversationId: string,
  key: string,
  { maximize }: { maximize?: boolean } = {},
): void {
  useSpaceRailRequest.setState({ requested: { conversationId, key, maximize } });
}

/**
 * Takes the space out of full screen so the conversation shows: in the side panel of
 * `conversationId`, or beside New session for null.
 */
export function exitSpaceRailFullScreen(conversationId: string | null): void {
  if (conversationId === null) useSpaceRailRequest.setState({ newSessionMaximized: false });
  else useSpaceRailRequest.setState({ exitFullScreen: { conversationId } });
}

/** Whether the space beside New session fills the screen. */
export function setSpaceNewSessionTabMaximized(maximized: boolean): void {
  useSpaceRailRequest.setState({ newSessionMaximized: maximized });
}

/**
 * Whether the space `spaceId` fills the screen now: in a session's side panel, or beside New
 * session, where the full screen space is the only one showing.
 */
export function spaceFillsScreen(spaceId: string): boolean {
  const state = useSpaceRailRequest.getState();
  return state.fullScreenSpaceId === spaceId || state.newSessionMaximized;
}

/**
 * Opens the Create session menu beside the full screen space that has no session yet. With
 * `review`, the menu shows the message space code wrote for the session before Create session
 * can send it.
 */
/**
 * Opens the Open session menu of the full screen space beside `sessionId`, for a control of its
 * composer that only shows there (the composer's own picker shortcuts and commands ask).
 */
export function requestSpaceSessionMenu(sessionId: string): void {
  useSpaceRailRequest.setState({ sessionMenuRequested: sessionId });
}

/** Takes a request to open `sessionId`'s Open session menu; true when there was one. */
export function takeSpaceSessionMenuRequest(sessionId: string): boolean {
  if (useSpaceRailRequest.getState().sessionMenuRequested !== sessionId) return false;
  useSpaceRailRequest.setState({ sessionMenuRequested: null });
  return true;
}

export function requestSpaceCreateSessionMenu(review: SpacePromptReview | null = null): void {
  useSpaceRailRequest.setState({ createSessionMenuRequested: true, createSessionReview: review });
}

/** Forgets the message the Create session menu was showing, once its session exists. */
export function clearSpaceCreateSessionReview(): void {
  if (useSpaceRailRequest.getState().createSessionReview === null) return;
  useSpaceRailRequest.setState({ createSessionReview: null });
}

/** Notes that *spaceId*'s Create session menu shows the message space code wrote. */
export function noteSpaceCreateSessionReviewShown(spaceId: string): void {
  if (useSpaceRailRequest.getState().createSessionReviewShownFor === spaceId) return;
  useSpaceRailRequest.setState({ createSessionReviewShownFor: spaceId });
}

/** Notes that *spaceId*'s menu no longer shows it; another space's note is left alone. */
export function forgetSpaceCreateSessionReviewShown(spaceId: string): void {
  if (useSpaceRailRequest.getState().createSessionReviewShownFor !== spaceId) return;
  useSpaceRailRequest.setState({ createSessionReviewShownFor: null });
}

/** Takes a request to open the Create session menu; true when there was one. */
export function takeSpaceCreateSessionMenuRequest(): boolean {
  if (!useSpaceRailRequest.getState().createSessionMenuRequested) return false;
  useSpaceRailRequest.setState({ createSessionMenuRequested: false });
  return true;
}

/** The count kept for `spaceId`; an ID such as "constructor" is as ordinary as any other. */
export function spaceCount(counts: Record<string, number>, spaceId: string): number {
  return Object.hasOwn(counts, spaceId) ? counts[spaceId] : 0;
}

/** Notes that a frame of `spaceId` connected to its space. */
export function noteSpaceFrameConnected(spaceId: string): void {
  useSpaceRailRequest.setState((state) => ({
    frameConnections: {
      ...state.frameConnections,
      [spaceId]: spaceCount(state.frameConnections, spaceId) + 1,
    },
  }));
}

/** Notes that a frame of `spaceId` missed its connection deadline. */
export function noteSpaceFrameTimedOut(spaceId: string): void {
  useSpaceRailRequest.setState((state) => ({
    frameTimeouts: {
      ...state.frameTimeouts,
      [spaceId]: spaceCount(state.frameTimeouts, spaceId) + 1,
    },
  }));
}

/** Notes that the session started beside `spaceId` couldn't show it. */
export function noteSpaceStartFailed(spaceId: string): void {
  useSpaceRailRequest.setState((state) => ({
    failedStarts: {
      ...state.failedStarts,
      [spaceId]: spaceCount(state.failedStarts, spaceId) + 1,
    },
  }));
}

/** Notes which full screen space a session's URL names that its panel can't show, if any. */
export function noteSpaceFullScreenUnavailable(
  unavailable: { conversationId: string; spaceId: string } | null,
): void {
  const current = useSpaceRailRequest.getState().fullScreenUnavailable;
  if (
    current?.conversationId === unavailable?.conversationId &&
    current?.spaceId === unavailable?.spaceId
  )
    return;
  useSpaceRailRequest.setState({ fullScreenUnavailable: unavailable });
}

/**
 * Whether a space fills the screen over `conversationId`, or is about to: its URL names one the
 * panel hasn't shown or ruled out yet. Its new messages stay unread meanwhile.
 */
export function spaceCoversConversation(
  state: SpaceRailState,
  conversationId: string | undefined,
  urlSpace: string | null,
): boolean {
  if (state.fullScreenSpaceId !== null) return true;
  if (conversationId !== undefined && state.handoffCover === conversationId) return true;
  if (conversationId === undefined || urlSpace === null) return false;
  const unavailable = state.fullScreenUnavailable;
  return !(unavailable?.conversationId === conversationId && unavailable.spaceId === urlSpace);
}

/** Notes the session a handoff's cover still hides (see `handoffCover`), or `null`. */
export function noteSpaceHandoffCover(conversationId: string | null): void {
  if (useSpaceRailRequest.getState().handoffCover === conversationId) return;
  useSpaceRailRequest.setState({ handoffCover: conversationId });
}

/**
 * Starts the opening screen for a space whose link was opened in this tab. The frame counts
 * taken now are the baseline a connection after this point is measured from.
 */
export function beginSpaceOpening(spaceId: string, name: string | null): void {
  const state = useSpaceRailRequest.getState();
  if (state.opening?.spaceId === spaceId) {
    if (name !== null && state.opening.name !== name)
      useSpaceRailRequest.setState({ opening: { ...state.opening, name } });
    return;
  }
  useSpaceRailRequest.setState({
    opening: {
      spaceId,
      name,
      connections: spaceCount(state.frameConnections, spaceId),
      failures: spaceCount(state.failedStarts, spaceId),
      timeouts: spaceCount(state.frameTimeouts, spaceId),
    },
    // A "can't show it" mark left by an earlier visit would end this open at once.
    ...(state.fullScreenUnavailable?.spaceId === spaceId ? { fullScreenUnavailable: null } : {}),
  });
}

/** Ends the opening screen, for `spaceId` only when given; a no-op for any other space. */
export function endSpaceOpening(spaceId?: string): void {
  const opening = useSpaceRailRequest.getState().opening;
  if (opening === null || (spaceId !== undefined && opening.spaceId !== spaceId)) return;
  useSpaceRailRequest.setState({ opening: null });
}

export function clearSpaceRailRequest(): void {
  useSpaceRailRequest.setState({ requested: null });
}

/** Forgets every request; for tests. */
export function resetSpaceRailRequests(): void {
  useSpaceRailRequest.setState({
    requested: null,
    exitFullScreen: null,
    newSessionMaximized: false,
    fullScreenSpaceId: null,
    fullScreenBySpace: new Map(),
    fullScreenBySessionSpace: new Map(),
    shownSpaceId: null,
    createSessionMenuRequested: false,
    sessionMenuRequested: null,
    createSessionReview: null,
    createSessionReviewShownFor: null,
    frameConnections: {},
    failedStarts: {},
    frameTimeouts: {},
    fullScreenUnavailable: null,
    handoffCover: null,
    opening: null,
  });
  unsavedChanges = [];
  writeSpaceFullScreenModes(emptySpaceFullScreenModes());
}
