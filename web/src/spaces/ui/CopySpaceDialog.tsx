import { type FormEvent, useId, useState } from "react";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import type { Space } from "@/spaces/api/spaceApi";
import { spaceBoardPath } from "@/spaces/host/spacePages";
import { useNavigate } from "@/lib/routing";
import { SpaceErrorNotice } from "./SpaceErrorNotice";
import { MAX_SPACE_NAME_LENGTH } from "./SpaceTemplateGallery";
import { inAppSpaceOpen, spaceErrorMessage } from "./spaceNavigation";
import { useCopySpace } from "./spaceQueries";

/** Makes a copy the viewer owns of a published space, then opens it. */
export function CopySpaceDialog({
  space,
  onClose,
  onCloseAutoFocus,
}: {
  space: Pick<Space, "id" | "name">;
  onClose: () => void;
  /** Where focus goes once the dialog closes; Radix's default is the element that opened it. */
  onCloseAutoFocus?: (event: Event) => void;
}) {
  const copy = useCopySpace();
  const navigate = useNavigate();
  const [name, setName] = useState(`Copy of ${space.name}`.slice(0, MAX_SPACE_NAME_LENGTH));
  const [includeData, setIncludeData] = useState(false);
  const nameId = useId();
  const dataId = useId();
  const trimmed = name.trim();
  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (!trimmed || copy.isPending) return;
    copy.mutate(
      { spaceId: space.id, name: trimmed, includeData },
      {
        onSuccess: (copied) => {
          onClose();
          navigate(spaceBoardPath(copied.id), { state: inAppSpaceOpen("new") });
        },
      },
    );
  };
  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open && !copy.isPending) onClose();
      }}
    >
      <DialogContent className="sm:max-w-md" onCloseAutoFocus={onCloseAutoFocus}>
        <form onSubmit={submit} className="flex flex-col gap-4">
          <DialogHeader>
            <DialogTitle>Make a copy</DialogTitle>
            <DialogDescription>
              A space of your own with this one’s published version. Comments and sharing stay with
              the original, and later changes to either don’t reach the other.
            </DialogDescription>
          </DialogHeader>
          <div className="flex flex-col gap-1.5">
            <label htmlFor={nameId} className="text-sm font-medium text-muted-foreground">
              Name
            </label>
            <Input
              id={nameId}
              value={name}
              autoFocus
              maxLength={MAX_SPACE_NAME_LENGTH}
              onFocus={(event) => event.currentTarget.select()}
              onChange={(event) => setName(event.target.value)}
            />
          </div>
          <div className="flex items-center gap-2">
            <Checkbox
              id={dataId}
              checked={includeData}
              componentId="spaces.copy.include_data"
              onCheckedChange={(checked) => setIncludeData(checked === true)}
            />
            <label htmlFor={dataId} className="text-sm">
              Copy its data too
            </label>
          </div>
          {copy.isError && (
            <SpaceErrorNotice
              title="Couldn’t copy the space"
              error={spaceErrorMessage(copy.error)}
            />
          )}
          <DialogFooter className="border-t-0 bg-transparent">
            <Button type="button" variant="ghost" onClick={onClose} disabled={copy.isPending}>
              Cancel
            </Button>
            <Button
              type="submit"
              loading={copy.isPending}
              disabled={!trimmed}
              componentId="spaces.copy"
            >
              Make a copy
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
