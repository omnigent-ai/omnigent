import { useMemo } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { HouseIcon, XIcon } from "lucide-react";
import { toast } from "sonner";
import { Alert, AlertDescription } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Spinner } from "@/components/ui/spinner";
import { factoryKeys, setHomeSpace, writeErrorMessage } from "@/lib/factoryApi";
import { ApiError } from "@/lib/sessionsApi";
import { createStoredPreference } from "@/lib/storedChoicePreference";
import type { Space } from "@/spaces/api/spaceApi";

/** A conflict over the Home space names the current one; other 409s are shown inline. */
function homeSpaceTaken(error: unknown): boolean {
  return (
    error instanceof ApiError &&
    error.status === 409 &&
    error.responseDetails !== null &&
    "home_space_id" in error.responseDetails
  );
}

/** Whether the owner hid this project's Home space suggestion in this browser, and how to hide it. */
export function useHomeSpaceNoticeDismissal(projectId: string) {
  const dismissal = useMemo(
    () =>
      createStoredPreference<boolean>(
        `omnigent.factoryBoard.homeSpaceDismissed.${projectId}`,
        (stored) => stored === "true",
        false,
      ),
    [projectId],
  );
  return { dismissed: dismissal.use(), dismiss: () => dismissal.write(true) };
}

export function FactoryHomeSpaceNotice({
  projectId,
  candidates,
  onChoose,
  onDismiss,
}: {
  projectId: string;
  candidates: readonly Space[];
  onChoose: () => void;
  onDismiss: () => void;
}) {
  const queryClient = useQueryClient();
  const save = useMutation({
    mutationFn: (spaceId: string) => setHomeSpace(projectId, spaceId, null),
    onSuccess: (updated) => {
      queryClient.setQueryData(factoryKeys.settings(projectId), updated);
      void queryClient.invalidateQueries({ queryKey: factoryKeys.settings(projectId) });
    },
    onError: (error) => {
      if (homeSpaceTaken(error)) {
        void queryClient.invalidateQueries({ queryKey: factoryKeys.settings(projectId) });
        toast("The Home space was already set. Showing the current Home space.");
      }
    },
  });
  if (candidates.length === 0) return null;
  const onlyCandidate = candidates.length === 1 ? candidates[0] : null;
  return (
    <div className="mx-4 mb-3">
      <Alert
        role="note"
        aria-label="Home space"
        className="flex flex-wrap items-center gap-3 *:[svg]:translate-y-0"
      >
        <HouseIcon aria-hidden className="size-4 shrink-0" />
        <AlertDescription className="min-w-0 flex-1 font-medium text-foreground">
          {onlyCandidate
            ? `${onlyCandidate.name} is ready for this project's Home tab.`
            : "Choose a space for this project's Home tab."}
        </AlertDescription>
        {onlyCandidate ? (
          <>
            <Button
              size="sm"
              disabled={save.isPending}
              onClick={() => save.mutate(onlyCandidate.id)}
            >
              {save.isPending && <Spinner className="size-4" aria-label="Saving Home space" />}
              Set as Home
            </Button>
            <Button variant="outline" size="sm" disabled={save.isPending} onClick={onChoose}>
              Choose…
            </Button>
          </>
        ) : (
          <Button size="sm" onClick={onChoose}>
            Choose Home space…
          </Button>
        )}
        <Button
          variant="ghost"
          size="icon-sm"
          aria-label="Dismiss Home space suggestion"
          title="Hide for this project in this browser"
          onClick={onDismiss}
        >
          <XIcon aria-hidden className="size-4" />
        </Button>
        {save.isError && !homeSpaceTaken(save.error) && (
          <p role="alert" className="w-full text-sm text-destructive">
            Couldn’t set the Home space: {writeErrorMessage(save.error)}
          </p>
        )}
      </Alert>
    </div>
  );
}
