// Choose or unlink the Space shown in a Factory project's Home tab (project owner only).

import { useEffect, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { CheckIcon, HouseIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Spinner } from "@/components/ui/spinner";
import { factoryKeys, setHomeSpace, writeErrorMessage } from "@/lib/factoryApi";
import { Link } from "@/lib/routing";
import { ApiError } from "@/lib/sessionsApi";
import { cn } from "@/lib/utils";
import type { Space } from "@/spaces/api/spaceApi";
import { useSpaces } from "@/spaces/ui/spaceQueries";
import { readFactorySettings } from "./useFactoryProject";
import { FactoryRemoveHomeSpaceDialog } from "./FactoryRemoveHomeSpaceDialog";

/** The spaces the picker offers; templates are blueprints, not runnable project Home pages. */
export function homeSpaceCandidates(spaces: readonly Space[] | undefined): Space[] {
  return (spaces ?? []).filter((space) => space.share_mode !== "template");
}

export function FactoryHomeSpaceDialog({
  projectId,
  projectName,
  onClose,
  onSaved,
}: {
  projectId: string;
  projectName: string;
  onClose: () => void;
  onSaved?: (spaceId: string | null) => void;
}) {
  const queryClient = useQueryClient();
  const settings = useQuery({
    queryKey: factoryKeys.settings(projectId),
    queryFn: () => readFactorySettings(projectId),
    retry: false,
    staleTime: 30_000,
  });
  const spaces = useSpaces();
  const supported = settings.data !== undefined && "home_space_id" in settings.data;
  const currentId = settings.data?.home_space_id ?? null;
  const [chosenId, setChosenId] = useState<string | null | undefined>(undefined);
  const [removeHomeSpaceFor, setRemoveHomeSpaceFor] = useState<string | null>(null);
  const selectedId = chosenId === undefined ? currentId : chosenId;

  const activeProject = useRef<string | null>(projectId);
  useEffect(() => {
    activeProject.current = projectId;
    return () => {
      activeProject.current = null;
    };
  }, [projectId]);

  const save = useMutation({
    mutationFn: ({
      spaceId,
      expectedHomeSpaceId,
    }: {
      spaceId: string | null;
      expectedHomeSpaceId?: string;
    }) => setHomeSpace(projectId, spaceId, expectedHomeSpaceId),
    onSuccess: (updated, { spaceId }) => {
      queryClient.setQueryData(factoryKeys.settings(projectId), updated);
      void queryClient.invalidateQueries({ queryKey: factoryKeys.settings(projectId) });
      // Do not navigate after the dialog unmounts or switches to another project.
      if (activeProject.current !== projectId) return;
      onSaved?.(spaceId);
      onClose();
    },
    onError: (error) => {
      if (error instanceof ApiError && error.status === 409) {
        setChosenId(undefined);
        void queryClient.invalidateQueries({ queryKey: factoryKeys.settings(projectId) });
      }
    },
  });
  if (removeHomeSpaceFor !== null && removeHomeSpaceFor !== currentId && !save.isPending) {
    setRemoveHomeSpaceFor(null);
  }

  const candidates = homeSpaceCandidates(spaces.data);
  const canSave =
    supported &&
    !save.isPending &&
    selectedId !== null &&
    selectedId !== currentId &&
    !settings.isPending;

  if (removeHomeSpaceFor !== null) {
    return (
      <FactoryRemoveHomeSpaceDialog
        projectName={projectName}
        pending={save.isPending}
        error={
          save.isError ? `Couldn’t remove Home space: ${writeErrorMessage(save.error)}` : undefined
        }
        onClose={() => setRemoveHomeSpaceFor(null)}
        onConfirm={() => save.mutate({ spaceId: null, expectedHomeSpaceId: removeHomeSpaceFor })}
      />
    );
  }

  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open && !save.isPending) onClose();
      }}
    >
      <DialogContent
        className="sm:max-w-md"
        data-testid="factory-home-space-dialog"
        onEscapeKeyDown={(event) => {
          if (save.isPending) event.preventDefault();
        }}
        onPointerDownOutside={(event) => {
          if (save.isPending) event.preventDefault();
        }}
      >
        <DialogHeader>
          <DialogTitle>Home space</DialogTitle>
          <DialogDescription>
            Choose one of your spaces to show in the Home tab for {projectName}.
          </DialogDescription>
        </DialogHeader>

        <div className="min-h-24">
          {spaces.isPending || settings.isPending ? (
            <div className="flex justify-center py-8">
              <Spinner className="size-5 text-muted-foreground" aria-label="Loading spaces" />
            </div>
          ) : !supported ? (
            <p role="alert" className="py-4 text-sm text-muted-foreground">
              This server doesn’t support Home spaces yet.
            </p>
          ) : spaces.isError ? (
            <div role="alert" className="flex flex-col items-start gap-2 py-4 text-sm">
              <p className="text-muted-foreground">Couldn’t load your spaces.</p>
              <Button variant="outline" size="sm" onClick={() => void spaces.refetch()}>
                Try again
              </Button>
            </div>
          ) : candidates.length === 0 ? (
            <div className="flex flex-col items-start gap-2 rounded-lg border border-dashed border-border p-4 text-sm">
              <p className="text-muted-foreground">You don’t have any spaces yet.</p>
              <Button variant="outline" size="sm" asChild>
                <Link to="/space" onClick={onClose}>
                  Open Spaces
                </Link>
              </Button>
            </div>
          ) : (
            <div
              role="radiogroup"
              aria-label="Your spaces"
              className="flex max-h-64 flex-col gap-1 overflow-y-auto pr-1"
            >
              {candidates.map((space) => {
                const selected = selectedId === space.id;
                return (
                  <button
                    key={space.id}
                    type="button"
                    role="radio"
                    aria-checked={selected}
                    onClick={() => setChosenId(space.id)}
                    className={cn(
                      "flex w-full items-center gap-2.5 rounded-md border px-3 py-2 text-left text-sm transition-colors",
                      selected
                        ? "border-primary bg-accent/60 text-foreground"
                        : "border-transparent hover:bg-accent/40",
                    )}
                  >
                    <HouseIcon
                      className="size-4 shrink-0 text-muted-foreground"
                      aria-hidden="true"
                    />
                    <span className="min-w-0 flex-1 truncate font-medium">{space.name}</span>
                    {!space.published_revision && (
                      <span className="shrink-0 text-xs text-muted-foreground">Draft</span>
                    )}
                    {selected && (
                      <CheckIcon className="size-4 shrink-0 text-primary" aria-hidden="true" />
                    )}
                  </button>
                );
              })}
            </div>
          )}
        </div>

        {save.isError && (
          <p role="alert" className="text-sm text-destructive">
            Couldn’t update the Home space: {writeErrorMessage(save.error)}
          </p>
        )}

        <DialogFooter className="gap-2 sm:justify-between">
          {currentId !== null ? (
            <Button
              type="button"
              variant="ghost"
              className="text-destructive hover:text-destructive"
              disabled={save.isPending}
              onClick={() => {
                save.reset();
                setRemoveHomeSpaceFor(currentId);
              }}
            >
              Remove Home space
            </Button>
          ) : (
            <span />
          )}
          <div className="flex items-center gap-2">
            <Button type="button" variant="outline" onClick={onClose} disabled={save.isPending}>
              Cancel
            </Button>
            <Button
              type="button"
              disabled={!canSave}
              onClick={() => {
                if (selectedId !== null) save.mutate({ spaceId: selectedId });
              }}
            >
              Save
            </Button>
          </div>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
