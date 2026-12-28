// Opening a space beside its session, for the space's link page and the Spaces menu alike.
import type { QueryClient } from "@tanstack/react-query";

import type { Conversation } from "@/hooks/useConversations";
import type { Space } from "@/spaces/api/spaceApi";
import {
  knownSpaceSession,
  openSpaceAtKnownSession,
  openSpaceFullScreen,
} from "@/spaces/host/spaceSession";
import { sessionSpacesKey, spaceContentQuery } from "./spaceQueries";

export interface SpaceOpen {
  /** Opened at once beside the session this tab last opened the space beside. */
  atKnownSession: boolean;
  /** Settles once the server has answered and the space is opened, or fails. */
  done: Promise<void>;
}

/**
 * Opens `space` beside its session through `open`, which receives the session page's URL. When
 * the session this tab last opened it beside still exists and still shows it, `open` runs at
 * once and the server is asked afterwards; otherwise the session is looked up first.
 */
export function startSpaceOpen(
  space: Space,
  open: (url: string) => void,
  {
    fullScreen,
    loadedRows,
    queryClient,
    wanted,
  }: {
    fullScreen: boolean;
    /** Whether the open is still wanted; once false, it changes nothing more. */
    wanted?: () => boolean;
    /** The sessions the sidebar has loaded: a session among them exists. */
    loadedRows: readonly Conversation[] | undefined;
    queryClient: QueryClient;
  },
): SpaceOpen {
  // The content loads while the viewer's session is looked up, so its frame finds it there.
  if (space.published_revision) {
    void queryClient.prefetchQuery(spaceContentQuery(space, space.published_revision));
  }
  const known = space.permissions.publish ? knownSpaceSession(space.id) : null;
  const shownThere =
    known !== null &&
    (loadedRows ?? []).some((row) => row.id === known) &&
    (queryClient.getQueryData<Space[]>(sessionSpacesKey(known)) ?? []).some(
      (shown) => shown.id === space.id,
    );
  if (known !== null && shownThere) {
    return {
      atKnownSession: true,
      done: openSpaceAtKnownSession(space, known, open, { fullScreen, wanted }),
    };
  }
  return {
    atKnownSession: false,
    done: openSpaceFullScreen(space, open, { fullScreen, wanted }),
  };
}
