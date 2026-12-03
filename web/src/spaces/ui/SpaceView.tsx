// A space with its controls and comments, as a session's side panel and New session show it.
// Its actions, quotes and addressed comments go to `sessionId` when it is shown beside a
// session, and otherwise to the viewer's space session.
import { type ReactNode, useCallback, useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { InfoIcon, Loader2Icon, TriangleAlertIcon } from "lucide-react";
import { useQuery, useQueryClient } from "@tanstack/react-query";

import { Button } from "@/components/ui/button";
import { CommentsPanel } from "@/shell/CommentsPanel";
import { type Space, type SpaceContent, getSpaceContent } from "@/spaces/api/spaceApi";
import { SpaceFrame } from "@/spaces/host/SpaceFrame";
import { openSpaceSession } from "@/spaces/host/spaceSession";
import { SPACE_SDK_VERSION } from "@/spaces/sdk/spaceProtocol";
import { SpaceBuildingState } from "./SpaceBuildingState";
import { SpaceErrorNotice } from "./SpaceErrorNotice";
import { SpaceCommentsButton } from "./SpaceToolbar";
import { spaceErrorMessage, useSpaceNavigate } from "./spaceNavigation";
import { SPACES_KEY } from "./spaceQueries";
import { useSpaceComments } from "./useSpaceComments";

// A space's frame is recreated when the viewer leaves and returns, so its published content
// stays cached well past the default 5 minutes. It is keyed by revision, and a publish loads again.
const SPACE_CONTENT_GC_TIME_MS = 30 * 60 * 1000;

function permissionsKey({ permissions }: Space): string {
  return [permissions.read, permissions.write_data, permissions.publish, permissions.manage]
    .map(Number)
    .join("");
}

// The content's capabilities are the viewer's, so access that changes loads it again.
function spaceContentKey(space: Space, revision: string) {
  return [...SPACES_KEY, "content", space.id, revision, permissionsKey(space)] as const;
}

/**
 * While a newly published revision loads, the page keeps running the one before it, so a
 * design change doesn't blank the space. Only for the same space seen with the same access:
 * another space, or changed access, waits for its own content.
 */
function previousRevisionOfSameSpace(space: Space) {
  const key = spaceContentKey(space, "");
  return (
    previous: SpaceContent | undefined,
    previousQuery: { queryKey: readonly unknown[] } | undefined,
  ) => {
    const before = previousQuery?.queryKey;
    if (!previous || !before) return undefined;
    const sameSpace = before[key.length - 3] === key[key.length - 3];
    const sameAccess = before[key.length - 1] === key[key.length - 1];
    return sameSpace && sameAccess ? previous : undefined;
  };
}

function PublishedSpace({
  space,
  revision,
  sessionId,
  onReloadSpace,
  onContentLoaded,
  onAddComment,
}: {
  space: Space;
  revision: string;
  sessionId?: string;
  onReloadSpace: () => void;
  onContentLoaded?: (content: SpaceContent) => void;
  onAddComment?: Parameters<typeof SpaceFrame>[0]["onAddComment"];
}) {
  // Once the viewer has used the page, it keeps the revision on screen until they reload: a
  // newer one would remount the frame and clear what they typed.
  const [pageUsed, setPageUsed] = useState(false);
  const [usedRevision, setUsedRevision] = useState(revision);
  const contentRevision = pageUsed ? usedRevision : revision;
  const content = useQuery<SpaceContent, Error, SpaceContent, readonly unknown[]>({
    queryKey: spaceContentKey(space, contentRevision),
    queryFn: ({ signal }) => getSpaceContent(space.id, signal),
    staleTime: Infinity,
    gcTime: SPACE_CONTENT_GC_TIME_MS,
    placeholderData: previousRevisionOfSameSpace(space),
  });
  const [revisionChanged, setRevisionChanged] = useState(false);
  const shownRevision = content.isPlaceholderData ? undefined : content.data?.revision_id;
  // The new version arrived: its notice is done.
  useEffect(() => {
    if (shownRevision !== undefined) setRevisionChanged(false);
  }, [shownRevision]);
  // The page learned that a newer revision is published: load it now rather than at the next
  // poll, so the page does not sit on errors about a revision that is gone. A used page waits.
  const onRevisionChanged = useCallback(() => {
    setRevisionChanged(true);
    if (!pageUsed) onReloadSpace();
  }, [onReloadSpace, pageUsed]);
  const pageFrameRef = useRef<HTMLDivElement>(null);
  // The revision the frame is running: while the next one loads, that is the previous content.
  const displayedRevision = content.data?.revision_id ?? revision;
  const markPageUsed = useCallback(() => {
    if (pageUsed) return;
    setUsedRevision(displayedRevision);
    setPageUsed(true);
  }, [displayedRevision, pageUsed]);
  // Focus moving into the sandboxed frame blurs this window and leaves the frame as the active
  // element; focus events don't cross into this document, so that is how the page is seen used.
  useEffect(() => {
    const onWindowBlur = () =>
      setTimeout(() => {
        if (pageFrameRef.current?.contains(document.activeElement)) markPageUsed();
      }, 0);
    window.addEventListener("blur", onWindowBlur);
    return () => window.removeEventListener("blur", onWindowBlur);
  }, [markPageUsed]);
  useEffect(() => {
    if (content.data && !content.isPlaceholderData) onContentLoaded?.(content.data);
  }, [content.data, content.isPlaceholderData, onContentLoaded]);

  if (content.isPending) {
    return (
      <div className="flex min-h-60 flex-1 items-center justify-center gap-2 text-ui text-muted-foreground">
        <Loader2Icon className="size-4 animate-spin" />
        Loading space…
      </div>
    );
  }
  if (content.isError) {
    return (
      <SpaceErrorNotice
        className="m-3"
        title="Couldn’t load the space"
        error={content.error}
        onRetry={() => void content.refetch()}
      />
    );
  }
  if (content.data.sdk_version !== SPACE_SDK_VERSION) {
    return (
      <SpaceErrorNotice
        className="m-3"
        title="This space needs a newer version of Omnigent"
        error="Its page was written for an SDK this app doesn’t support yet."
      />
    );
  }
  return (
    <div className="flex min-h-0 flex-1 flex-col">
      {content.isPlaceholderData && !revisionChanged && (
        <div
          role="status"
          className="flex shrink-0 items-center gap-2 border-b border-border bg-muted/40 px-3 py-1.5 text-sm text-muted-foreground"
        >
          <Loader2Icon className="size-3.5 shrink-0 animate-spin" />
          Updating to the new version…
        </div>
      )}
      {revisionChanged && !pageUsed && (
        <div
          role="status"
          className="flex shrink-0 items-center gap-2 border-b border-border bg-muted/40 px-3 py-2 text-ui"
        >
          <InfoIcon className="size-4 shrink-0 text-muted-foreground" />
          <span className="flex-1">A newer version of this space was published. Loading it…</span>
          <Button
            variant="outline"
            size="sm"
            componentId="spaces.load_new_version"
            onClick={() => {
              setRevisionChanged(false);
              onReloadSpace();
            }}
          >
            Load new version
          </Button>
        </div>
      )}
      {pageUsed && (revisionChanged || revision !== usedRevision) && (
        <div
          role="status"
          className="flex shrink-0 items-center gap-2 border-b border-border bg-muted/40 px-3 py-2 text-ui"
        >
          <InfoIcon className="size-4 shrink-0 text-muted-foreground" />
          <span className="flex-1">
            New version available. Reloading clears what you typed here.
          </span>
          <Button
            variant="outline"
            size="sm"
            componentId="spaces.reload_new_version"
            onClick={() => {
              setPageUsed(false);
              setRevisionChanged(false);
              onReloadSpace();
            }}
          >
            Reload
          </Button>
        </div>
      )}
      <div ref={pageFrameRef} className="flex min-h-0 flex-1 flex-col">
        <SpaceFrame
          // A change to the viewer's access starts the page again, with what it may do now.
          key={`${content.data.revision_id}:${permissionsKey(space)}`}
          app={space}
          content={content.data}
          onRevisionChanged={onRevisionChanged}
          sessionId={sessionId}
          onAddComment={onAddComment}
        />
      </div>
    </div>
  );
}

export interface SpaceViewProps {
  space: Space;
  /** The session it is shown beside, in that session's side panel; none beside New session. */
  sessionId?: string;
  /** Reloads the space, after it publishes a version or its sharing changes. */
  onReloadSpace: () => void;
  /** The space's controls, given the comments toggle to place among them. */
  renderToolbar: (commentsButton: ReactNode) => ReactNode;
  /** Where the controls go instead of above the space: the side panel's bar in full screen. */
  toolbarTarget: HTMLElement | null;
  onContentLoaded?: (content: SpaceContent) => void;
  /** Whether it fills the screen, with its session out of sight. */
  fullScreen?: boolean;
  /** Shows the session it is shown with, leaving full screen. */
  onOpenSession?: () => void;
}

export function SpaceView({
  space,
  sessionId,
  onReloadSpace,
  renderToolbar,
  toolbarTarget,
  onContentLoaded,
  fullScreen = false,
  onOpenSession,
}: SpaceViewProps) {
  const navigate = useSpaceNavigate();
  const queryClient = useQueryClient();
  const address = useCallback(
    (message: string, onDelivered: (sessionId: string) => void) =>
      openSpaceSession(space, message, navigate, {
        deliver: true,
        reveal: false,
        railSessionId: sessionId,
        onDelivered,
      }),
    [navigate, sessionId, space],
  );
  const comments = useSpaceComments(space, space.permissions.publish ? address : undefined);
  const controls = (
    <div className="flex min-w-0 flex-1 items-center gap-1">
      {renderToolbar(<SpaceCommentsButton comments={comments} />)}
    </div>
  );
  const reload = useCallback(() => {
    void queryClient.invalidateQueries({ queryKey: [...SPACES_KEY, "content", space.id] });
    onReloadSpace();
  }, [onReloadSpace, queryClient, space.id]);
  return (
    <div className="flex min-h-0 flex-1 flex-col">
      {toolbarTarget ? (
        createPortal(controls, toolbarTarget)
      ) : (
        <div
          role="toolbar"
          aria-label={`${space.name} controls`}
          className="flex shrink-0 items-center gap-1 border-b border-border px-4 py-1.5"
        >
          {controls}
        </div>
      )}
      {comments.error !== undefined && (
        <div className="flex shrink-0 items-center gap-2 border-b border-border px-3 py-1.5 text-sm text-destructive">
          <TriangleAlertIcon className="size-3.5 shrink-0" />
          <span className="min-w-0 truncate">
            Couldn’t update the comments: {spaceErrorMessage(comments.error)}
          </span>
        </div>
      )}
      <div className="flex min-h-0 flex-1">
        <div className="flex min-w-0 flex-1 flex-col">
          {space.published_revision ? (
            <PublishedSpace
              // A new revision of this space keeps its state; another space starts afresh.
              key={space.id}
              space={space}
              revision={space.published_revision}
              sessionId={sessionId}
              onReloadSpace={reload}
              onContentLoaded={onContentLoaded}
              onAddComment={comments.canComment ? comments.startComment : undefined}
            />
          ) : (
            <SpaceBuildingState
              spaceId={space.id}
              canPublish={space.permissions.publish}
              besideSession={sessionId !== undefined}
              onOpenSession={fullScreen ? onOpenSession : undefined}
              onPublished={onReloadSpace}
            />
          )}
        </div>
        {comments.open && <CommentsPanel {...comments.panel} />}
      </div>
    </div>
  );
}
