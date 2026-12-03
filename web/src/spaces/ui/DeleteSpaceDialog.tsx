import { type QueryClient, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";

import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { type Space, type SpaceDeletion, restoreSpace } from "@/spaces/api/spaceApi";
import { SpaceErrorNotice } from "./SpaceErrorNotice";
import { invalidateSpaces, useDiscardDraftSpace, useDeleteSpace } from "./spaceQueries";

// How long the Undo notice stays up after a delete.
export const UNDO_NOTICE_MS = 15_000;

/**
 * The notice after a delete: Undo brings the space back while the server can still restore it.
 * Where it can't, the notice only says what was deleted.
 */
export function announceSpaceDeleted(
  space: Pick<Space, "id" | "name">,
  deletion: SpaceDeletion,
  queryClient: QueryClient,
): void {
  const label = `“${space.name}” deleted`;
  if (deletion.restorableUntil === null) {
    toast(label);
    return;
  }
  toast(label, {
    duration: UNDO_NOTICE_MS,
    action: {
      label: "Undo",
      onClick: () => {
        restoreSpace(space.id).then(
          () => invalidateSpaces(queryClient),
          () => toast.error(`Couldn’t restore “${space.name}”.`),
        );
      },
    },
  });
}

/**
 * Confirms deleting a space for everyone it is shared with, or, for an unbuilt draft, discarding
 * it. Once deleted, the notice offers Undo where the server can restore the space.
 */
export function DeleteSpaceDialog({
  space,
  draft = false,
  undoable = false,
  onClose,
  onDeleted,
  onCloseAutoFocus,
}: {
  space: Pick<Space, "id" | "name">;
  /** The space is the viewer's unbuilt draft: the dialog discards it rather than deletes it. */
  draft?: boolean;
  /** The viewer owns the space, the only one who can undo a delete. */
  undoable?: boolean;
  onClose: () => void;
  onDeleted?: () => void;
  /** Where focus goes once the dialog closes; Radix's default is the element that opened it. */
  onCloseAutoFocus?: (event: Event) => void;
}) {
  const info = useServerInfo();
  const restorable = undoable && info !== "loading" && info.space_restore === true;
  const queryClient = useQueryClient();
  const deleteSpace = useDeleteSpace();
  const discardDraft = useDiscardDraftSpace();
  const pending = draft ? discardDraft : deleteSpace;
  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open && !pending.isPending) onClose();
      }}
    >
      <DialogContent onCloseAutoFocus={onCloseAutoFocus}>
        <DialogHeader>
          <DialogTitle>{draft ? "Discard draft?" : "Delete space?"}</DialogTitle>
          <DialogDescription>
            {draft ? (
              <>
                “<span className="font-semibold break-all text-foreground">{space.name}</span>”
                hasn’t been built yet. Discarding it removes the description you wrote for it.
              </>
            ) : (
              <>
                “<span className="font-semibold break-all text-foreground">{space.name}</span>”, its
                data and its versions will be removed for everyone it is shared with. Sessions that
                worked on it are kept.{" "}
                {restorable
                  ? "You can undo this from the notice that follows."
                  : "This can’t be undone."}
              </>
            )}
          </DialogDescription>
        </DialogHeader>
        {pending.isError && (
          <SpaceErrorNotice
            title={draft ? "Couldn’t discard the draft" : "Couldn’t delete the space"}
            error={pending.error}
          />
        )}
        <DialogFooter className="border-t-0 bg-transparent">
          <Button variant="ghost" onClick={onClose} disabled={pending.isPending}>
            Cancel
          </Button>
          <Button
            variant="destructive"
            loading={pending.isPending}
            componentId={draft ? "spaces.discard" : "spaces.delete"}
            onClick={() => {
              if (draft) {
                discardDraft.mutate(space.id, {
                  onSuccess: (deletion) => {
                    if (deletion === null) {
                      // A session took the draft meanwhile: the server kept it.
                      toast(`“${space.name}” was started in a session, so it was kept.`);
                    } else {
                      announceSpaceDeleted(space, deletion, queryClient);
                    }
                    onClose();
                    onDeleted?.();
                  },
                });
                return;
              }
              deleteSpace.mutate(space.id, {
                onSuccess: (deletion) => {
                  announceSpaceDeleted(space, deletion, queryClient);
                  onClose();
                  onDeleted?.();
                },
              });
            }}
          >
            {draft ? "Discard draft" : "Delete space"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
