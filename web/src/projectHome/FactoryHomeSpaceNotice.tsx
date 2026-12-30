import { useMutation, useQueryClient } from "@tanstack/react-query";
import { HouseIcon, XIcon } from "lucide-react";
import { toast } from "sonner";
import { Alert, AlertDescription } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Spinner } from "@/components/ui/spinner";
import {
  dismissHomeSpaceSuggestion,
  factoryKeys,
  linkHomeSpaceIfEmpty,
  writeErrorMessage,
  type FactorySettings,
} from "@/lib/factoryApi";
import { ApiError } from "@/lib/sessionsApi";
import type { Space } from "@/spaces/api/spaceApi";
import { useSpaces } from "@/spaces/ui/spaceQueries";
import { homeSpaceCandidates } from "./FactoryHomeSpaceDialog";

/** A conflict over the Home space names the current one; other 409s are shown inline. */
function homeSpaceTaken(error: unknown): boolean {
  return (
    error instanceof ApiError &&
    error.status === 409 &&
    error.responseDetails !== null &&
    "home_space_id" in error.responseDetails
  );
}

/** The suggested Space while the owner may still link it: it exists, they own it, it isn't a template. */
export function suggestableHomeSpace(space: Space | undefined): Space | null {
  if (!space || space.share_mode === "template" || space.owner_id !== space.viewer_id) return null;
  return space;
}

export function FactoryHomeSpaceNotice({
  projectId,
  space,
  onChoose,
}: {
  projectId: string;
  space: Space;
  onChoose: () => void;
}) {
  const queryClient = useQueryClient();
  const showSettings = (updated: FactorySettings) => {
    queryClient.setQueryData(factoryKeys.settings(projectId), updated);
    void queryClient.invalidateQueries({ queryKey: factoryKeys.settings(projectId) });
  };
  const save = useMutation({
    mutationFn: () => linkHomeSpaceIfEmpty(projectId, space.id),
    onSuccess: showSettings,
    onError: (error) => {
      if (homeSpaceTaken(error)) {
        void queryClient.invalidateQueries({ queryKey: factoryKeys.settings(projectId) });
        toast("The Home space was already set. Showing the current Home space.");
      }
    },
  });
  const dismiss = useMutation({
    mutationFn: () => dismissHomeSpaceSuggestion(projectId),
    onSuccess: showSettings,
  });
  const busy = save.isPending || dismiss.isPending;
  // The picker's list, read only while the notice shows; it offers another only if one exists.
  const others = homeSpaceCandidates(useSpaces().data).some((other) => other.id !== space.id);
  return (
    <div className="mx-4 mb-3">
      <Alert
        role="note"
        aria-label="Home space"
        className="flex flex-wrap items-center gap-3 border-warning/50 bg-warning/10 *:[svg]:translate-y-0 *:[svg]:text-[#8f5c0a] dark:*:[svg]:text-warning"
      >
        <HouseIcon aria-hidden className="size-4 shrink-0" />
        <AlertDescription className="min-w-0 flex-1 font-medium text-foreground">
          {`${space.name} is ready for this project's Home tab.`}
        </AlertDescription>
        <Button size="sm" disabled={busy} onClick={() => save.mutate()}>
          {save.isPending && <Spinner className="size-4" aria-label="Saving Home space" />}
          Set as Home
        </Button>
        {others && (
          <Button variant="outline" size="sm" disabled={busy} onClick={onChoose}>
            Choose another
          </Button>
        )}
        <Button
          variant="ghost"
          size="icon-sm"
          aria-label="Dismiss Home space suggestion"
          title="Don't suggest a Home space for this project again"
          disabled={busy}
          onClick={() => dismiss.mutate()}
        >
          <XIcon aria-hidden className="size-4" />
        </Button>
        {save.isError && !homeSpaceTaken(save.error) && (
          <p role="alert" className="w-full text-sm text-destructive">
            Couldn’t set the Home space: {writeErrorMessage(save.error)}
          </p>
        )}
        {dismiss.isError && (
          <p role="alert" className="w-full text-sm text-destructive">
            Couldn’t hide the suggestion: {writeErrorMessage(dismiss.error)}
          </p>
        )}
      </Alert>
    </div>
  );
}
