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
import { useDeleteSpace } from "./spaceQueries";

/** Confirms deleting a space for everyone it is shared with. */
export function DeleteSpaceDialog({
  space,
  onClose,
  onDeleted,
  onCloseAutoFocus,
}: {
  space: Pick<Space, "id" | "name">;
  onClose: () => void;
  onDeleted?: () => void;
  /** Where focus goes once the dialog closes; Radix's default is the element that opened it. */
  onCloseAutoFocus?: (event: Event) => void;
}) {
  const deleteSpace = useDeleteSpace();
  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open && !deleteSpace.isPending) onClose();
      }}
    >
      <DialogContent onCloseAutoFocus={onCloseAutoFocus}>
        <DialogHeader>
          <DialogTitle>Delete space?</DialogTitle>
          <DialogDescription>
            “<span className="font-semibold break-all text-foreground">{space.name}</span>”, its
            data and its versions will be deleted for everyone it is shared with. Sessions that
            worked on it are kept.
          </DialogDescription>
        </DialogHeader>
        {deleteSpace.isError && (
          <SpaceErrorNotice title="Couldn’t delete the space" error={deleteSpace.error} />
        )}
        <DialogFooter className="border-t-0 bg-transparent">
          <Button variant="ghost" onClick={onClose} disabled={deleteSpace.isPending}>
            Cancel
          </Button>
          <Button
            variant="destructive"
            loading={deleteSpace.isPending}
            componentId="spaces.delete"
            onClick={() =>
              deleteSpace.mutate(space.id, {
                onSuccess: () => {
                  onClose();
                  onDeleted?.();
                },
              })
            }
          >
            Delete space
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
