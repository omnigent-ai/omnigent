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
import type { Space } from "@/spaces/api/spaceApi";
import { SpaceErrorNotice } from "./SpaceErrorNotice";
import { useDeleteSpace, useDiscardDraftSpace } from "./spaceQueries";

/**
 * Confirms deleting a space for everyone it is shared with, or, for an unbuilt draft,
 * discarding it. Neither can be undone.
 */
export function DeleteSpaceDialog({
  space,
  draft = false,
  onClose,
  onDeleted,
  onCloseAutoFocus,
}: {
  space: Pick<Space, "id" | "name">;
  /** The space is the viewer's unbuilt draft: the dialog discards it rather than deletes it. */
  draft?: boolean;
  onClose: () => void;
  onDeleted?: () => void;
  /** Where focus goes once the dialog closes; Radix's default is the element that opened it. */
  onCloseAutoFocus?: (event: Event) => void;
}) {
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
                hasn’t been built by you yet. Discarding it removes it for everyone it is shared
                with, and its description with it. Sessions that worked on it are kept. This can’t
                be undone.
              </>
            ) : (
              <>
                “<span className="font-semibold break-all text-foreground">{space.name}</span>”, its
                data and its versions will be deleted for everyone it is shared with. Sessions that
                worked on it are kept. This can’t be undone.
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
                  onSuccess: (deleted) => {
                    if (!deleted) {
                      // A session took the draft meanwhile: the server kept it.
                      toast(`“${space.name}” was started in a session, so it was kept.`);
                    }
                    onClose();
                    onDeleted?.();
                  },
                });
                return;
              }
              deleteSpace.mutate(space.id, {
                onSuccess: () => {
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
