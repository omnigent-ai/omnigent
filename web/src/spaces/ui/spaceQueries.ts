// Query hooks for spaces: the viewer's list, those shared with them, one space, the viewer's
// shelf (pinned spaces) and the spaces each session shows in its side panel. The sidebar,
// every session's side panel and the space pages share these caches.
import { useCallback, useEffect } from "react";
import {
  type QueryClient,
  useMutation,
  useQueries,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { toast } from "sonner";

import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isFeatureEnabled } from "@/lib/capabilities";
import { ApiError } from "@/lib/sessionsApi";
import {
  type Space,
  type SpaceShelf,
  copySpace,
  deleteSpace,
  discardUnbuiltSpace,
  getSessionSpaceChoices,
  getSessionSpaces,
  getSpace,
  getSpaceContent,
  getSpaceSession,
  getSpaceShelf,
  linkSpaceToSession,
  listSharedSpaces,
  listSpaces,
  pinSpace,
  renameSpace,
} from "@/spaces/api/spaceApi";
import {
  clearSpaceRailRequest,
  requestSpaceRailTab,
  useSpaceRailRequest,
} from "@/lib/spaceRailTabs";
import { dropSpaceFrames } from "@/spaces/host/spaceFrameCache";
import {
  onSessionSpacesChanged,
  onSpaceShownForActions,
  spaceRailKey,
} from "@/spaces/host/spaceSession";

export const SPACES_KEY = ["spaces"] as const;
export const SPACE_LIST_KEY = [...SPACES_KEY, "list"] as const;
export const SHARED_SPACES_KEY = [...SPACES_KEY, "shared"] as const;
export const SPACE_SHELF_KEY = [...SPACES_KEY, "shelf"] as const;

export function spaceKey(spaceId: string) {
  return [...SPACES_KEY, "space", spaceId] as const;
}

export function sessionSpacesKey(sessionId: string) {
  return [...SPACES_KEY, "session", sessionId] as const;
}

// Outside `SPACES_KEY`: refreshing the spaces must not read every pinned space's session again.
export function spaceSessionKey(spaceId: string) {
  return ["space-session", spaceId] as const;
}

// Its own prefix: the session's shown list is updated in place by prefix, which this list isn't.
export function sessionSpaceChoicesKey(sessionId: string) {
  return [...SPACES_KEY, "choices", sessionId] as const;
}

// A space's frame is recreated when the viewer leaves and returns, so its published content
// stays cached well past the default 5 minutes. It is keyed by revision, and a publish loads again.
const SPACE_CONTENT_GC_TIME_MS = 30 * 60 * 1000;

export function permissionsKey({ permissions }: Space): string {
  return [permissions.read, permissions.write_data, permissions.publish, permissions.manage]
    .map(Number)
    .join("");
}

// The content's capabilities are the viewer's, so access that changes loads it again.
export function spaceContentKey(space: Space, revision: string) {
  return [...SPACES_KEY, "content", space.id, revision, permissionsKey(space)] as const;
}

/** A space revision's published content, as its page loads it. */
export function spaceContentQuery(space: Space, revision: string) {
  return {
    queryKey: spaceContentKey(space, revision),
    queryFn: ({ signal }: { signal: AbortSignal }) => getSpaceContent(space.id, signal),
    staleTime: Infinity,
    gcTime: SPACE_CONTENT_GC_TIME_MS,
  };
}

// An agent can add a space to its session while the side panel is open.
const SESSION_SPACES_POLL_MS = 30_000;
// How often an open space checks that the viewer can still open it, and at what access.
const SPACE_POLL_MS = 30_000;
const MAX_RETRIES = 3;

/** Retries a failed space fetch, except when the space is gone, which another try won't fix. */
function retrySpaceQuery(failureCount: number, error: unknown): boolean {
  return failureCount < MAX_RETRIES && !isSpaceUnavailable(error);
}

/**
 * Whether a space request failed because the viewer can't open the space: it was deleted, or
 * it is no longer shared with them. The server answers both with 404, so they can't be told apart.
 */
export function isSpaceUnavailable(error: unknown): boolean {
  return error instanceof ApiError && (error.status === 404 || error.status === 403);
}

/** Whether the server has spaces. */
export function useSpacesEnabled(): boolean {
  return isFeatureEnabled(useServerInfo(), "spaces");
}

/** The spaces the viewer owns. */
export function useSpaces() {
  return useQuery({
    queryKey: SPACE_LIST_KEY,
    queryFn: ({ signal }) => listSpaces(signal),
  });
}

/** Spaces other people share with the viewer or their groups. */
export function useSharedSpaces(enabled = true) {
  return useQuery({
    queryKey: SHARED_SPACES_KEY,
    queryFn: ({ signal }) => listSharedSpaces(signal),
    enabled,
  });
}

/**
 * One space. An open one checks again on focus and every so often, so a change to the viewer's
 * access (or the space's deletion) reaches the view. With `withOrigin`, a cached copy that
 * leaves out where the space was made from (a list's or a rename's answer) is read again; once
 * the origin is known it is never read again for it, since a space's origin doesn't change.
 */
export function useSpace(
  spaceId: string | null,
  { watch = false, withOrigin = false }: { watch?: boolean; withOrigin?: boolean } = {},
) {
  return useQuery({
    queryKey: spaceKey(spaceId ?? ""),
    queryFn: ({ signal }) => getSpace(spaceId!, signal),
    enabled: spaceId !== null,
    retry: retrySpaceQuery,
    refetchOnWindowFocus: watch,
    refetchInterval: watch ? SPACE_POLL_MS : false,
    // Only when asked: an explicit staleTime would replace the app's default for every reader.
    ...(withOrigin && {
      staleTime: (query: { state: { data?: Space } }) =>
        query.state.data?.origin === undefined ? 0 : Infinity,
    }),
  });
}

/** The space, from the cache when it has it, else read from the server. */
export function ensureSpace(queryClient: QueryClient, spaceId: string): Promise<Space> {
  return queryClient.ensureQueryData({
    queryKey: spaceKey(spaceId),
    queryFn: ({ signal }) => getSpace(spaceId, signal),
  });
}

/** The viewer's shelf, while spaces are on. */
export function useSpaceShelf() {
  const enabled = useSpacesEnabled();
  return useQuery({
    queryKey: SPACE_SHELF_KEY,
    queryFn: ({ signal }) => getSpaceShelf(signal),
    enabled,
    staleTime: 30_000,
  });
}

// A space's session changes rarely, and this tab hears of the changes it makes itself.
const SPACE_SESSION_STALE_MS = 5 * 60 * 1000;

function spaceSessionQuery(spaceId: string, enabled: boolean) {
  return {
    queryKey: spaceSessionKey(spaceId),
    queryFn: ({ signal }: { signal: AbortSignal }) => getSpaceSession(spaceId, signal),
    enabled,
    staleTime: SPACE_SESSION_STALE_MS,
    retry: false,
  };
}

/** The viewer's space session for `spaceId`: where its actions go. Null for none, or not known. */
export function useSpaceSessionId(spaceId: string): string | null {
  const enabled = useSpacesEnabled();
  const { data } = useQuery(spaceSessionQuery(spaceId, enabled));
  return data ?? null;
}

/** `useSpaceSessionId` for each of `spaceIds`, in order, sharing its cached answers. */
export function useSpaceSessionIds(spaceIds: readonly string[]): (string | null)[] {
  const enabled = useSpacesEnabled();
  return useQueries({
    queries: spaceIds.map((spaceId) => spaceSessionQuery(spaceId, enabled)),
    combine: (results) => results.map((result) => result.data ?? null),
  });
}

/**
 * The spaces shown beside a session (undefined until loaded or while spaces are off), and
 * whether the first answer is in: a panel waits for it before deciding a saved tab is gone.
 */
export function useSessionSpacesQuery(
  sessionId: string,
  enabled = true,
): { spaces: Space[] | undefined; settled: boolean } {
  const spacesEnabled = useSpacesEnabled();
  const on = spacesEnabled && enabled;
  const { data, isPending } = useQuery({
    queryKey: sessionSpacesKey(sessionId),
    queryFn: ({ signal }) => getSessionSpaces(sessionId, signal),
    enabled: on,
    refetchInterval: SESSION_SPACES_POLL_MS,
    // Back on the page, the tabs catch up with changes made elsewhere (a rename, a lost share).
    refetchOnWindowFocus: true,
    staleTime: 10_000,
  });
  return { spaces: on ? data : undefined, settled: !on || !isPending };
}

/** The spaces shown beside a session; undefined until loaded or while spaces are off. */
export function useSessionSpaces(sessionId: string, enabled = true): Space[] | undefined {
  return useSessionSpacesQuery(sessionId, enabled).spaces;
}

/**
 * The spaces the viewer can show beside a session, shown or hidden, for the "Show space" menus.
 * Only fetched while spaces are on and the session is a real one.
 */
export function useSessionSpaceChoices(sessionId: string, enabled = true) {
  const spacesEnabled = useSpacesEnabled();
  return useQuery({
    queryKey: sessionSpaceChoicesKey(sessionId),
    queryFn: ({ signal }) => getSessionSpaceChoices(sessionId, signal),
    enabled: spacesEnabled && enabled,
    staleTime: 10_000,
  });
}

/**
 * Keeps the side panels' caches current when space code links a space to a session, so its
 * tab shows without waiting for the next poll. Mounted wherever such a link can be made.
 */
export function useLinkedSpacesSync(): void {
  const queryClient = useQueryClient();
  useEffect(
    () =>
      onSessionSpacesChanged((sessionId, spaces) => {
        queryClient.setQueryData(sessionSpacesKey(sessionId), spaces);
        void queryClient.invalidateQueries({ queryKey: sessionSpaceChoicesKey(sessionId) });
      }),
    [queryClient],
  );
  // A space shown beside a session to take its actions may have that session as its own now.
  useEffect(
    () =>
      onSpaceShownForActions((spaceId, sessionId) =>
        refreshSpaceSession(queryClient, spaceId, sessionId),
      ),
    [queryClient],
  );
}

/**
 * Reads a space's session again after the space was shown beside `sessionId` to take its
 * actions, unless that is the session already known. A lookup still on its way was asked before
 * the show, so it is cancelled rather than left to land over the newer answer.
 */
function refreshSpaceSession(queryClient: QueryClient, spaceId: string, sessionId: string): void {
  const queryKey = spaceSessionKey(spaceId);
  const settled = queryClient.isFetching({ queryKey }) === 0;
  if (settled && queryClient.getQueryData(queryKey) === sessionId) return;
  void queryClient
    .cancelQueries({ queryKey })
    .then(() => queryClient.invalidateQueries({ queryKey }));
}

/** Replaces a space wherever it is cached, for example after a rename. */
export function updateCachedSpace(queryClient: QueryClient, space: Space): void {
  const replace = (items: Space[] | undefined) =>
    items?.map((item) => (item.id === space.id ? { ...item, ...space } : item));
  // A space's origin never changes, and a rename's answer leaves it out: keep the one known.
  queryClient.setQueryData<Space>(spaceKey(space.id), (cached) =>
    space.origin === undefined && cached?.origin !== undefined
      ? { ...space, origin: cached.origin }
      : space,
  );
  queryClient.setQueryData<Space[]>(SPACE_LIST_KEY, replace);
  queryClient.setQueriesData<Space[]>({ queryKey: [...SPACES_KEY, "session"] }, replace);
  queryClient.setQueryData<SpaceShelf>(SPACE_SHELF_KEY, (shelf) =>
    shelf
      ? {
          ...shelf,
          pinned: shelf.pinned.map((pin) =>
            pin.id === space.id ? { ...pin, name: space.name } : pin,
          ),
        }
      : shelf,
  );
}

/** Marks every space cache stale, after a change the caches can't patch (sharing, delete). */
export function invalidateSpaces(queryClient: QueryClient): void {
  void queryClient.invalidateQueries({ queryKey: SPACES_KEY });
}

export function usePinSpace() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ spaceId, pinned }: { spaceId: string; pinned: boolean }) =>
      pinSpace(spaceId, pinned),
    onSuccess: (shelf) => queryClient.setQueryData(SPACE_SHELF_KEY, shelf),
  });
}

// Writes to the viewer's session shelves run one at a time, in the order they were made, so a
// show never lands before a hide made earlier and the final state is the last choice's.
const SESSION_SHELF_SCOPE = { id: "spaces-session-shelf" } as const;

/**
 * Shows a space beside a session, or hides it there (`shown: false`). Hiding only takes it off
 * this session's shelf: the space and its session are unchanged, and it stays one the viewer can
 * show again. `handlesActions: false` shows it without sending the space's actions to the session.
 */
export function useShowSpaceInSession() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({
      spaceId,
      sessionId,
      shown,
      handlesActions = true,
    }: {
      spaceId: string;
      sessionId: string;
      shown: boolean;
      handlesActions?: boolean;
    }) => linkSpaceToSession(spaceId, sessionId, shown, { handlesActions }),
    scope: SESSION_SHELF_SCOPE,
    onSuccess: (spaces, { spaceId, sessionId, shown, handlesActions = true }) => {
      queryClient.setQueryData(sessionSpacesKey(sessionId), spaces);
      void queryClient.invalidateQueries({ queryKey: sessionSpaceChoicesKey(sessionId) });
      // A session shown the space to take its actions may now be the viewer's space session.
      if (shown && handlesActions) refreshSpaceSession(queryClient, spaceId, sessionId);
    },
  });
}

/**
 * Brings a space into view in a session's side panel, without taking its actions from the session
 * they belong to. The tab is requested before the show, so choosing another tab meanwhile takes the
 * request back. The show itself is decided when its turn
 * comes on the shelf's queue, from the panel's list then: a hide still in flight has settled by
 * then, and a space the panel lists needs no show.
 */
export function useRevealSpaceInSession(sessionId: string) {
  const queryClient = useQueryClient();
  const reveal = useMutation({
    mutationFn: ({ spaceId, sessionId: target }: { spaceId: string; sessionId: string }) => {
      const listed = (queryClient.getQueryData<Space[]>(sessionSpacesKey(target)) ?? []).some(
        (item) => item.id === spaceId,
      );
      return listed
        ? Promise.resolve(null)
        : linkSpaceToSession(spaceId, target, true, { handlesActions: false });
    },
    scope: SESSION_SHELF_SCOPE,
    onSuccess: (spaces, { sessionId: target }) => {
      if (spaces !== null) queryClient.setQueryData(sessionSpacesKey(target), spaces);
      void queryClient.invalidateQueries({ queryKey: sessionSpaceChoicesKey(target) });
    },
  });
  const { mutateAsync } = reveal;
  return useCallback(
    async (space: { id: string; name: string }) => {
      requestSpaceRailTab(sessionId, spaceRailKey(space.id));
      const request = useSpaceRailRequest.getState().requested;
      try {
        await mutateAsync({ spaceId: space.id, sessionId });
      } catch {
        // Only this request: the viewer may have asked for another space since.
        if (useSpaceRailRequest.getState().requested === request) clearSpaceRailRequest();
        toast.error(`Couldn't show ${space.name} in this session`);
        invalidateSpaces(queryClient);
      }
    },
    [mutateAsync, queryClient, sessionId],
  );
}

export function useRenameSpace() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ spaceId, name }: { spaceId: string; name: string }) =>
      renameSpace(spaceId, name),
    onSuccess: (space) => updateCachedSpace(queryClient, space),
  });
}

/** Makes a copy the viewer owns, and lists it with their spaces. */
export function useCopySpace() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({
      spaceId,
      name,
      includeData,
    }: {
      spaceId: string;
      name?: string;
      includeData: boolean;
    }) => copySpace(spaceId, { name, includeData }),
    onSuccess: (space) => {
      updateCachedSpace(queryClient, space);
      invalidateSpaces(queryClient);
    },
  });
}

/** Deletes a space for everyone, and drops it from every cache. */
export function useDeleteSpace() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (spaceId: string) => deleteSpace(spaceId),
    onSuccess: (_result, spaceId) => {
      const without = (items: Space[] | undefined) => items?.filter((item) => item.id !== spaceId);
      queryClient.setQueryData<Space[]>(SPACE_LIST_KEY, without);
      queryClient.setQueriesData<Space[]>({ queryKey: [...SPACES_KEY, "session"] }, without);
      queryClient.removeQueries({ queryKey: spaceKey(spaceId) });
      dropSpaceFrames(spaceId);
      invalidateSpaces(queryClient);
    },
  });
}

/**
 * Discards an unbuilt draft, and drops it from every cache when it was deleted. A draft a session
 * took meanwhile is kept by the server; the list is refreshed then.
 */
export function useDiscardDraftSpace() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (spaceId: string) => discardUnbuiltSpace(spaceId),
    onSuccess: (deleted, spaceId) => {
      if (!deleted) {
        invalidateSpaces(queryClient);
        return;
      }
      const without = (items: Space[] | undefined) => items?.filter((item) => item.id !== spaceId);
      queryClient.setQueryData<Space[]>(SPACE_LIST_KEY, without);
      queryClient.setQueriesData<Space[]>({ queryKey: [...SPACES_KEY, "session"] }, without);
      queryClient.removeQueries({ queryKey: spaceKey(spaceId) });
      invalidateSpaces(queryClient);
    },
  });
}
