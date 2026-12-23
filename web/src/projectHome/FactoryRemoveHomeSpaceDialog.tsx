import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";

export function FactoryRemoveHomeSpaceDialog({
  projectName,
  pending,
  error,
  onClose,
  onConfirm,
}: {
  projectName: string;
  pending: boolean;
  error?: string;
  onClose: () => void;
  onConfirm: () => void;
}) {
  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open && !pending) onClose();
      }}
    >
      <DialogContent showCloseButton={!pending}>
        <DialogHeader>
          <DialogTitle>Remove Home space?</DialogTitle>
          <DialogDescription>
            The Home tab will be removed from {projectName}. The space itself won’t be deleted.
          </DialogDescription>
        </DialogHeader>
        {error && (
          <p role="alert" className="text-ui text-destructive">
            {error}
          </p>
        )}
        <DialogFooter>
          <Button variant="ghost" disabled={pending} onClick={onClose}>
            Cancel
          </Button>
          <Button variant="destructive" disabled={pending} loading={pending} onClick={onConfirm}>
            Remove Home space
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
