// A Factory project's Home tab: the linked Space rendered inside the project view.

import { useCallback, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { ExternalLinkIcon, MoreHorizontalIcon, RefreshCwIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Spinner } from "@/components/ui/spinner";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { Link } from "@/lib/routing";
import { cn } from "@/lib/utils";
import { useViewerId } from "@/hooks/useViewerId";
import { SpaceView } from "@/spaces/ui/SpaceView";
import { FactoryHomeSpaceComposer } from "./FactoryHomeSpaceComposer";
import { SPACES_KEY, isSpaceUnavailable, useSpace } from "@/spaces/ui/spaceQueries";

export function FactoryProjectHomeSpace({
  projectId,
  projectName,
  spaceId,
  active,
  unlinking = false,
  onChangeSpace,
  onUnlink,
}: {
  /** The project whose Home this is; the space may read its tickets. */
  projectId: string;
  projectName: string;
  spaceId: string;
  active: boolean;
  unlinking?: boolean;
  onChangeSpace: () => void;
  onUnlink: () => void;
}) {
  // Wait to load the space until the owner opens Home, so viewing Board adds no request.
  const [opened, setOpened] = useState(active);
  if (active && !opened) setOpened(true);

  const queryClient = useQueryClient();
  const viewerId = useViewerId();
  const space = useSpace(opened ? spaceId : null, { watch: active });
  const [refreshing, setRefreshing] = useState(false);

  const reloadSpace = useCallback(() => {
    void space.refetch();
  }, [space]);

  const refresh = useCallback(async () => {
    setRefreshing(true);
    try {
      await queryClient.invalidateQueries({ queryKey: [...SPACES_KEY, "content", spaceId] });
      await space.refetch();
    } finally {
      setRefreshing(false);
    }
  }, [queryClient, space, spaceId]);

  if (!opened) return null;

  if (space.isPending) {
    return (
      <div
        data-testid="factory-home-space"
        className="flex min-h-0 flex-1 items-center justify-center"
      >
        <Spinner className="size-5 text-muted-foreground" aria-label="Loading Home space" />
      </div>
    );
  }

  // Keep the running space mounted through transient background poll errors; replace it only
  // when the initial load failed or the space is gone / no longer readable.
  const unavailable =
    space.isError && (space.data === undefined || isSpaceUnavailable(space.error));
  if (unavailable || !space.data) {
    const missing = isSpaceUnavailable(space.error);
    return (
      <div
        role="alert"
        data-testid="factory-home-space"
        className="flex min-h-0 flex-1 flex-col items-center justify-center gap-3 p-6 text-center"
      >
        <p className="text-sm text-muted-foreground">
          {missing
            ? "This Home space is no longer available. It may have been deleted or unshared."
            : "Couldn’t load this project’s Home space."}
        </p>
        <div className="flex items-center gap-2">
          {!missing && (
            <Button variant="outline" size="sm" onClick={reloadSpace}>
              Try again
            </Button>
          )}
          <Button variant="outline" size="sm" onClick={onChangeSpace}>
            Choose another space
          </Button>
          <Button variant="ghost" size="sm" disabled={unlinking} onClick={onUnlink}>
            Remove Home space
          </Button>
        </div>
      </div>
    );
  }

  const busy = refreshing || space.isFetching;
  return (
    <div
      data-testid="factory-home-space"
      className="mx-4 mt-1 mb-4 flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden rounded-xl border border-border bg-background"
    >
      <SpaceView
        space={space.data}
        onReloadSpace={reloadSpace}
        toolbarTarget={null}
        ticketsProject={{ id: projectId, name: projectName }}
        ticketsViewerId={viewerId}
        ticketsActive={active}
        // Reply to a selection keeps Home, with the space session's composer over the space.
        hostedComposer={FactoryHomeSpaceComposer}
        renderToolbar={(commentsButton) => (
          <>
            <span className="min-w-0 truncate text-sm font-medium text-foreground">
              {space.data.name}
            </span>
            <div className="ml-auto flex shrink-0 items-center gap-1">
              <Tooltip>
                <TooltipTrigger asChild>
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon-sm"
                    aria-label="Refresh Home space"
                    aria-busy={busy || undefined}
                    disabled={busy}
                    onClick={() => void refresh()}
                  >
                    <RefreshCwIcon className={cn("size-4", busy && "animate-spin")} />
                  </Button>
                </TooltipTrigger>
                <TooltipContent side="bottom">Refresh</TooltipContent>
              </Tooltip>
              {commentsButton}
              <Button type="button" variant="outline" size="sm" asChild>
                <Link to={`/space/${space.data.id}`}>
                  <ExternalLinkIcon className="size-3.5" aria-hidden="true" />
                  Open
                </Link>
              </Button>
              <DropdownMenu>
                <DropdownMenuTrigger asChild>
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon-sm"
                    aria-label="Home space options"
                  >
                    <MoreHorizontalIcon className="size-4" />
                  </Button>
                </DropdownMenuTrigger>
                <DropdownMenuContent align="end">
                  <DropdownMenuItem onSelect={onChangeSpace}>Change space…</DropdownMenuItem>
                  <DropdownMenuItem variant="destructive" disabled={unlinking} onSelect={onUnlink}>
                    Remove Home space
                  </DropdownMenuItem>
                </DropdownMenuContent>
              </DropdownMenu>
            </div>
          </>
        )}
      />
    </div>
  );
}
